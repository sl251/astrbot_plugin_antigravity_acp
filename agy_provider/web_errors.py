"""Send stable panel errors through AstrBot's string-only iframe bridge."""

WEB_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def session_web_error(exc):
    statuses = {
        "CONFIG": 400, "PROVIDER_NOT_FOUND": 404, "SESSION_NOT_FOUND": 404,
        "BUSY": 409, "TOOL_RESULT_PENDING": 409, "FINALIZATION_PENDING": 409,
        "PROVIDER_INACTIVE": 409, "CLOSED": 503, "CLEANUP_PENDING": 503,
    }
    if exc.code not in statuses:
        return web_error("INTERNAL", "会话管理操作失败。", 500)
    return web_error(exc.code, exc.public_message, statuses[exc.code])


def web_error(code, message, status_code):
    from astrbot.api.web import error_response

    return error_response(f"[AGY:{code}] {message}", status_code=status_code,
                          data={"code": code}, headers=WEB_HEADERS)
