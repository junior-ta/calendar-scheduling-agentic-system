"""Stable error codes for tools and the future FSM, independent of wording."""


class ToolError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_input"):
        super().__init__(message)
        self.code = code

    def to_dict(self) -> dict:
        return {"code": self.code, "message": str(self)}
