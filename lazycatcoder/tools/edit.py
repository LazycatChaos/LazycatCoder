"""Enhanced file editing with multiple operations and safety checks.

Inspired by Claude Code's FileEditTool:
- Read state tracking (mtime/size based, not wall-clock TTL)
- Content validation (check if old_string exists and is unique)
- Quote style normalization (straight vs curly quotes)
- Multiple match detection with helpful suggestions
- Encoding and line ending preservation
- Detailed error messages with line numbers
- Unified diff output on success (capped, spill-aware)
"""

import difflib
import os
import re
from pathlib import Path
from typing import Literal, Optional, Tuple, List
from .base import Tool, ToolResult, ValidationResult, posix_path_hint


# Track file read state to prevent editing unread/stale files.
# Maps resolved path -> (st_mtime_ns, st_size). Comparing these two values
# answers "has the file changed since we read it?" without guessing from
# wall-clock time: a file read 20 minutes ago and untouched is still valid,
# while a file modified by a shell command 2 seconds ago is not.
_read_state: dict = {}

# Unified diff output caps (see plan 2.1.2): keep the diff from flooding context.
DIFF_MAX_LINES = 60
DIFF_MAX_CHARS = 2000


class EditFileTool(Tool):
    """Edit files with various operations: replace, insert, append, prepend."""

    name = "edit_file"
    description = (
        "Edit a file with various operations. "
        "For 'replace': old_string must appear exactly once in the file. "
        "For insert operations: specify the line number and content to insert. "
        "Always read the file first before editing. "
        "The tool will validate that your changes can be applied safely.\n\n"
        "CHUNKED APPENDING for large files: "
        "Use command='append' to add content to the end of a file. "
        "This is useful after write_file creates the initial file, "
        "then you append remaining content in chunks."
    )

    prompt_snippet = "Search-replace, insert, append, or prepend in files."
    prompt_guidelines = [
        "ALWAYS read a file's content before modifying it.",
        "For 'replace': include enough surrounding context in old_string to guarantee a unique match.",
        "Use command='append' to add content to the end of a file after write_file creates it.",
    ]

    search_hint = "edit existing files"

    @property
    def is_read_only(self) -> bool:
        return False

    @property
    def is_concurrency_safe(self) -> bool:
        return False

    parameters = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file to edit",
            },
            "command": {
                "type": "string",
                "description": "Operation type: 'replace', 'insert_after', 'insert_before', 'append', or 'prepend'",
                "enum": ["replace", "insert_after", "insert_before", "append", "prepend"],
            },
            "old_string": {
                "type": "string",
                "description": "For 'replace': exact text to find (must be unique in file)",
            },
            "new_string": {
                "type": "string",
                "description": "For 'replace': replacement text. For insert operations: content to insert",
            },
            "line_number": {
                "type": "integer",
                "description": "For 'insert_after'/'insert_before': the line number (1-based) to insert relative to",
            },
            "insert_line": {
                "type": "integer",
                "description": "Alternative parameter name for line_number",
            },
        },
        "required": ["file_path", "command", "new_string"],
    }

    def validate_input(self, file_path: str, command: str, new_string: str, **kwargs) -> ValidationResult:
        """Validate input before editing."""
        # Check file exists
        p = Path(file_path).expanduser().resolve()
        if not p.exists():
            return ValidationResult(
                valid=False,
                message=f"Error: File does not exist: {file_path}{posix_path_hint(file_path)}",
                error_code=1
            )
        
        if not p.is_file():
            return ValidationResult(
                valid=False,
                message=f"Error: Path is not a file: {file_path}",
                error_code=2
            )
        
        # Check the file has not changed since it was last read.
        # mtime/size comparison (not a wall-clock TTL): a file read long ago but
        # untouched is fine; a file modified by a shell command right after being
        # read is not. This closes the hole where `python -c` edits a file and
        # edit_file still believes its cached content is current.
        try:
            st = p.stat()
        except OSError as e:
            return ValidationResult(
                valid=False,
                message=f"Error: Cannot stat file: {e}",
                error_code=3
            )
        if _read_state.get(str(p)) != (st.st_mtime_ns, st.st_size):
            return ValidationResult(
                valid=False,
                message=(
                    f"Error: {file_path} changed since it was last read "
                    f"(possibly by a shell command). Re-read it first."
                ),
                error_code=3,
                meta={"suggestion": "read_file"}
            )
        
        # For replace command, validate old_string
        if command == "replace":
            old_string = kwargs.get("old_string")
            if not old_string:
                return ValidationResult(
                    valid=False,
                    message="Error: 'old_string' is required for 'replace' command",
                    error_code=4
                )
            
            # Read file and check for matches
            try:
                content = p.read_text(encoding="utf-8")
                
                # Normalize quotes (handle curly quotes)
                old_string_normalized = self._normalize_quotes(old_string)
                content_normalized = self._normalize_quotes(content)
                
                # Count matches
                matches = re.finditer(re.escape(old_string_normalized), content_normalized)
                match_positions = [(m.start(), m.end()) for m in matches]
                
                if len(match_positions) == 0:
                    # Try to find similar content
                    similar = self._find_similar_content(content, old_string)
                    msg = f"Error: '{old_string[:50]}...' not found in file."
                    if similar:
                        msg += f"\n\nSimilar content found:\n{similar}"
                    return ValidationResult(
                        valid=False,
                        message=msg,
                        error_code=5,
                        meta={"suggestion": "check_old_string"}
                    )
                
                if len(match_positions) > 1:
                    # Multiple matches - provide line numbers
                    lines = content.split('\n')
                    match_lines = []
                    for start, end in match_positions:
                        line_num = content[:start].count('\n') + 1
                        match_lines.append(f"  Line {line_num}")
                    
                    return ValidationResult(
                        valid=False,
                        message=f"Error: '{old_string[:50]}...' appears {len(match_positions)} times in the file. Must be unique.\n\nFound at:\n" + "\n".join(match_lines),
                        error_code=6,
                        meta={"suggestion": "make_old_string_more_specific"}
                    )
                
            except Exception as e:
                return ValidationResult(
                    valid=False,
                    message=f"Error reading file for validation: {e}",
                    error_code=7
                )
        
        # For insert operations, validate line_number
        if command in ["insert_after", "insert_before"]:
            line_number = kwargs.get("line_number") or kwargs.get("insert_line")
            if line_number is None:
                return ValidationResult(
                    valid=False,
                    message=f"Error: 'line_number' is required for '{command}' command",
                    error_code=8
                )
            
            if line_number < 1:
                return ValidationResult(
                    valid=False,
                    message=f"Error: line_number must be >= 1, got {line_number}",
                    error_code=9
                )
            
            # Check file has enough lines
            try:
                content = p.read_text(encoding="utf-8")
                total_lines = len(content.split('\n'))
                if command == "insert_after" and line_number > total_lines:
                    return ValidationResult(
                        valid=False,
                        message=f"Error: File has {total_lines} lines, but line_number={line_number}",
                        error_code=10
                    )
                if command == "insert_before" and line_number > total_lines + 1:
                    return ValidationResult(
                        valid=False,
                        message=f"Error: File has {total_lines} lines, but line_number={line_number}",
                        error_code=11
                    )
            except Exception as e:
                return ValidationResult(
                    valid=False,
                    message=f"Error reading file for validation: {e}",
                    error_code=12
                )
        
        return ValidationResult(valid=True)

    def _build_diff(self, old_content: str, new_content: str, file_path: str) -> str:
        """Build a capped unified diff between the stored-state contents.

        Both inputs must be in storage form (line endings preserved) so that a
        CRLF file does not produce a diff where every line appears changed.
        """
        old_lines = old_content.splitlines(keepends=True)
        new_lines = new_content.splitlines(keepends=True)

        diff_lines = list(difflib.unified_diff(
            old_lines, new_lines,
            fromfile=f"a/{Path(file_path).name}",
            tofile=f"b/{Path(file_path).name}",
            n=3,
        ))
        if not diff_lines:
            return ""

        # Normalize line endings inside the diff body so the output is readable
        # regardless of the file's storage form.
        rendered = []
        for line in diff_lines:
            line = line.replace('\r\n', '\n').replace('\r', '\n')
            if not line.endswith('\n'):
                # difflib omits the trailing newline marker; make it explicit.
                line += '\n\\ No newline at end of file\n'
            rendered.append(line)

        # Cap by line count and character count.
        total = len(rendered)
        kept = rendered[:DIFF_MAX_LINES]
        text = "".join(kept)
        if len(text) > DIFF_MAX_CHARS:
            text = text[:DIFF_MAX_CHARS]
            kept = text.splitlines(keepends=True)
        if total > len(kept):
            text += f"[diff truncated: {total - len(kept)} more lines]\n"
        return text

    def _normalize_quotes(self, text: str) -> str:
        """Normalize curly quotes to straight quotes."""
        # Map curly quotes to straight quotes
        quote_map = {
            '"': '"',  # Left double quotation mark
            '"': '"',  # Right double quotation mark
            "'": "'",  # Left single quotation mark
            "'": "'",  # Right single quotation mark
            '`': '`',  # Left single quotation mark (also used as backtick)
        }
        result = text
        for curly, straight in quote_map.items():
            result = result.replace(curly, straight)
        return result

    def _find_similar_content(self, content: str, target: str, max_distance: int = 3) -> Optional[str]:
        """Find content similar to target using simple string matching."""
        # Split into lines for line-by-line comparison
        content_lines = content.split('\n')
        target_lines = target.split('\n')
        
        if len(target_lines) == 1:
            # Single line search - find lines with similar words
            target_words = set(target.lower().split())
            similar_lines = []
            for i, line in enumerate(content_lines, 1):
                line_words = set(line.lower().split())
                # Check if most words match
                common = target_words & line_words
                if len(common) >= max(1, len(target_words) - max_distance):
                    similar_lines.append(f"  Line {i}: {line[:100]}...")
                    if len(similar_lines) >= 3:
                        break
            if similar_lines:
                return "\n".join(similar_lines)
        
        return None

    def execute(
        self,
        file_path: str,
        command: Literal["replace", "insert_after", "insert_before", "append", "prepend"],
        new_string: str,
        old_string: Optional[str] = None,
        line_number: Optional[int] = None,
        insert_line: Optional[int] = None,
    ) -> ToolResult:
        """Execute the file editing operation."""
        # Handle insert_line alias
        if line_number is None and insert_line is not None:
            line_number = insert_line
        
        # Validate input
        validation = self.validate_input(
            file_path=file_path,
            command=command,
            new_string=new_string,
            old_string=old_string,
            line_number=line_number,
        )
        if not validation.valid:
            return ToolResult(success=False, content=validation.message, error_code=validation.error_code)

        p = Path(file_path).expanduser().resolve()
        
        try:
            # Read with newline="" so line endings are preserved verbatim.
            # read_text() applies universal-newline translation, which would
            # make the CRLF detection below always see plain "\n".
            with open(p, "r", encoding="utf-8", newline="") as fh:
                content = fh.read()
            original_content = content
            
            # Detect line ending style
            if '\r\n' in content:
                line_ending = '\r\n'
            elif '\r' in content:
                line_ending = '\r'
            else:
                line_ending = '\n'
            
            # Normalize line endings for processing
            content = content.replace('\r\n', '\n').replace('\r', '\n')
            lines = content.split('\n')
            
            if command == "replace":
                # Normalize quotes for matching
                old_string_normalized = self._normalize_quotes(old_string)
                content_normalized = self._normalize_quotes(content)
                
                # Find and replace
                if old_string_normalized in content_normalized:
                    # Use original old_string for replacement to preserve formatting
                    content = content.replace(old_string, new_string, 1)
                else:
                    return ToolResult(success=False, content="Error: Could not find the exact text to replace. The file may have been modified.", error_code=5)
            
            elif command == "insert_after":
                if line_number < 1 or line_number > len(lines):
                    return ToolResult(success=False, content=f"Error: Invalid line number {line_number}. File has {len(lines)} lines.", error_code=10)
                # Insert after the specified line (1-based)
                insert_index = line_number  # 0-based index after the line
                new_lines = new_string.split('\n')
                lines[insert_index:insert_index] = new_lines
                content = '\n'.join(lines)
            
            elif command == "insert_before":
                if line_number < 1 or line_number > len(lines) + 1:
                    return ToolResult(success=False, content=f"Error: Invalid line number {line_number}. File has {len(lines)} lines.", error_code=11)
                # Insert before the specified line (1-based)
                insert_index = line_number - 1  # 0-based index before the line
                new_lines = new_string.split('\n')
                lines[insert_index:insert_index] = new_lines
                content = '\n'.join(lines)
            
            elif command == "append":
                if content and not content.endswith('\n'):
                    content += '\n'
                content += new_string
            
            elif command == "prepend":
                if new_string and not new_string.endswith('\n'):
                    new_string += '\n'
                content = new_string + content
            
            # Restore original line endings
            if line_ending != '\n':
                content = content.replace('\n', line_ending)
            
            # Write back. newline="" disables platform translation: content
            # already carries the file's original line endings, and letting
            # Python translate again would turn LF files into CRLF on Windows.
            with open(p, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)

            # Refresh read state: the file on disk is now exactly what we wrote,
            # so a follow-up edit should not be rejected as "changed since read".
            try:
                st = p.stat()
                _read_state[str(p)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass

            # Build the result: header + unified diff (capped).
            preview_lines = []
            if command == "replace":
                preview_lines.append(f"Replaced text in {file_path}")
            elif command in ["insert_after", "insert_before"]:
                preview_lines.append(f"{command.replace('_', ' ').title()} at line {line_number} in {file_path}")
            elif command == "append":
                preview_lines.append(f"Appended to {file_path}")
            elif command == "prepend":
                preview_lines.append(f"Prepended to {file_path}")

            diff_text = self._build_diff(original_content, content, file_path)
            if diff_text:
                preview_lines.append(diff_text.rstrip('\n'))
            else:
                preview_lines.append("(no textual change)")

            return ToolResult(success=True, content="\n".join(preview_lines))
        
        except Exception as e:
            return ToolResult(success=False, content=f"Error: Failed to edit file: {e}", error_code=99)

    def get_activity_description(self, kwargs: dict) -> str:
        """Get a short description of what the tool is doing."""
        file_path = kwargs.get("file_path", "")
        command = kwargs.get("command", "")
        return f"{command.replace('_', ' ').title()} in {Path(file_path).name}"


def record_file_read(file_path: str):
    """Record that a file was read (call this from ReadFileTool)."""
    p = Path(file_path).expanduser().resolve()
    try:
        st = p.stat()
    except OSError:
        return
    _read_state[str(p)] = (st.st_mtime_ns, st.st_size)
