import pytest
from django.contrib.sessions.models import Session


@pytest.mark.site
@pytest.mark.django_db
def test_health_does_not_create_a_session(client):
    """The Nomad probe must stay session-free.

    :param client: Django test client.
    """
    response = client.get("/health/")

    assert response.status_code == 200
    assert response.content == b"ok"
    assert "sessionid" not in response.cookies
    assert Session.objects.count() == 0
