"""Small console-shell endpoints that are not tied to workflow runtime data."""

from app.workflows.compat import CompatError, payload_of


PREFIXES = ("Onboarding/",)


def handle(request, endpoint, payload):
    action = str(endpoint or "").strip("/").split("/", 1)[-1].lower()
    payload_of(request)  # validate the JSON envelope, like the other groups
    if action == "status":
        # This deployment is configured through the main camera/workflow pages;
        # the vendor onboarding wizard has no equivalent state to persist.
        return {"onboardingCompleted": True}
    if action in {"complete", "reset"}:
        return {}
    raise CompatError("该引导功能尚未接入：" + endpoint)
