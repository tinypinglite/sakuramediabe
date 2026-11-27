class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict | None = None,
        response_headers: dict[str, str] | None = None,
        params: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.response_headers = response_headers
        self.params = params


class ImageDownloadError(Exception):
    pass
