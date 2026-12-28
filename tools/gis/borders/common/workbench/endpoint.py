"""One local endpoint for the review server, launcher and batch client."""
from http.client import HTTPConnection, HTTPException

ADDRESS = ("127.0.0.1", 8779)
ORIGIN = "http://%s:%d" % ADDRESS
SERVICE = b"pandolab-history-review"


def running():
    # Opening the workbench must not depend on remote data or the edit queue.
    connection = HTTPConnection(*ADDRESS, timeout=1)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        return response.status == 200 and response.read(len(SERVICE) + 1) == SERVICE
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()
