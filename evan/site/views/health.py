from django.http import HttpRequest, HttpResponse


def health(request: HttpRequest) -> HttpResponse:
    """Return a lightweight liveness response.

    The Nomad HTTP check uses this endpoint. It must not touch the session or
    CSRF machinery: ``CSRF_USE_SESSIONS`` would otherwise create a session row
    on every probe.

    :param request: The incoming request.
    :returns: Plain-text OK response.
    """
    return HttpResponse("ok", content_type="text/plain")
