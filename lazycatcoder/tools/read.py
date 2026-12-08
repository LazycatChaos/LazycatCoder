"""Enhanced file reading with line numbers and read tracking."""

from pathlib import Path
from typing import Optional
from .base import Tool, ToolResult, ValidationResult, posix_path_hint
from .edit import record_file_read


class ReadFileTool(Tool):
    """Read a file's contents with line numbers."""

    name = "read_file"
    description = (
        "Read a file's contents with line numbers. "
        "Always read a file before editing it. "
        "Use offset and limit parameters to read specific portions of large files. "
        "ALWAYS use this instead of bash cat/head/tail/Get-Content for reading files. "
    )

    prompt_snippet = "Read file contents with line numbers."
    prompt_guidelines = [
        "Always read a file before editing it. Use offset and limit for large files.",
        "ALWAYS use this tool instead of bash cat/head/tail/Get-Content for reading files.",
    ]

    search_hint = "read file contents"

    @property
    def is_read_only(self) -> bool:
        return True

    @property
    def is_concurrency_safe(self) -> bool:
        return True

    parameters = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file",
            },
            "offset": {
                "type": "integer",
                "description": "Start line (1-based). Default 1.",
            },
            "limit": {
                "type": "integer",
                "description": "Max lines to read. Default 2000.",
            },
        },
        "required": ["file_path"],
    }

    DEFAULT_OFFSET = 1
    DEFAULT_LIMIT = 2000
    MAX_LIMIT = 5000  # Prevent reading huge files

    def validate_input(self, file_path: str, **kwargs) -> ValidationResult:
        """Validate input parameters."""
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
                message=f"Error: Path is not a file: {file_path}{posix_path_hint(file_path)}",
                error_code=2
            )

        # 1.2: spill 文件（bash 截断落盘）豁免大小限制——它们就是要按
        # offset/limit 分页读的，10MB 拦截会把确定性出口变死胡同
        is_spill = ".lazycatcoder" in p.parts or "lazycatcoder-spill" in p.parts

        # Check file size (warn for very large files)
        try:
            file_size = p.stat().st_size
            if file_size > 10 * 1024 * 1024 and not is_spill:  # 10MB
                return ValidationResult(
                    valid=False,
                    message=f"⚠️ File is very large ({file_size / 1024 / 1024:.1f}MB). Consider using offset/limit to read portions.",
                    error_code=3,
                    meta={"suggestion": "use_offset_limit"}
                )
        except Exception as e:
            return ValidationResult(
                valid=False,
                message=f"Error checking file size: {e}",
                error_code=4
            )

        return ValidationResult(valid=True)

    def execute(
        self,
        file_path: str,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> ToolResult:
        """Read file contents with line numbers."""
        # Validate input
        validation = self.validate_input(file_path)
        if not validation.valid:
            return ToolResult(success=False, content=validation.message, error_code=validation.error_code)

        p = Path(file_path).expanduser().resolve()
        
        # Apply defaults
        offset = offset if offset is not None else self.DEFAULT_OFFSET
        limit = limit if limit is not None else self.DEFAULT_LIMIT
        
        # Enforce maximum limit
        if limit > self.MAX_LIMIT:
            limit = self.MAX_LIMIT
        
        try:
            # Read file
            content = p.read_text(encoding="utf-8")
            lines = content.splitlines()
            
            # Record that we read this file (for edit validation)
            record_file_read(str(p))
            
            # Apply offset and limit
            start_idx = max(0, offset - 1)  # Convert to 0-based
            end_idx = start_idx + limit
            selected_lines = lines[start_idx:end_idx]
            
            # Check if we're showing partial content
            total_lines = len(lines)
            was_truncated = end_idx < total_lines
            
            # Format with line numbers
            result_lines = []
            for i, line in enumerate(selected_lines, start=start_idx + 1):
                result_lines.append(f"{i}\t{line}")
            
            result = "\n".join(result_lines)
            
            # Add summary
            if was_truncated:
                result += f"\n\n[Showing lines {offset}-{end_idx} of {total_lines}. Use offset={end_idx + 1} to read more.]"
            elif total_lines > limit:
                result += f"\n\n[Showing all {total_lines} lines]"
            else:
                result += f"\n\n[End of file - {total_lines} lines total]"
            
            return ToolResult(success=True, content=result or "(empty file)")
        
        except UnicodeDecodeError as e:
            return ToolResult(
                success=False,
                content=f"Error: Unable to decode file as UTF-8. The file may be binary or use a different encoding.\nDetails: {e}",
                error_code=10,
            )
        except Exception as e:
            return ToolResult(success=False, content=f"Error: {e}", error_code=99)

    def get_activity_description(self, kwargs: dict) -> str:
        """Get a short description of what the tool is doing."""
        file_path = kwargs.get("file_path", "")
        offset = kwargs.get("offset", self.DEFAULT_OFFSET)
        limit = kwargs.get("limit", self.DEFAULT_LIMIT)
        return f"Reading {Path(file_path).name} (lines {offset}-{offset + limit})"
