"""Session bridge for the vendored console login form."""

from django.views.decorators.csrf import csrf_exempt

from app.workflows.compat import CompatError, fail, ok, payload_of


@csrf_exempt
def login(request):
    from django.contrib.auth.models import User

    from app.utils.GlobalUtils import g_session_key_user

    try:
        body = payload_of(request)
    except Exception:
        return fail("请求格式错误")
    account = str(body.get("account") or body.get("username") or "").strip()
    password = str(body.get("password") or body.get("pwd") or "")
    if not account or not password:
        return fail("请输入账号和密码")
    user = User.objects.filter(username=account).first()
    if user is None or not user.is_active or not user.check_password(password):
        return fail("账号或密码错误")
    request.session[g_session_key_user] = {
        "id": user.id, "username": user.username, "email": user.email,
        "is_superuser": user.is_superuser, "is_active": user.is_active, "is_staff": user.is_staff,
    }
    request.session.save()
    return ok({"token": request.session.session_key, "mtk": request.session.session_key,
               "account": user.username})


PREFIXES = ("login/",)


def handle(request, endpoint, payload):
    action = str(endpoint or "").strip("/").split("/", 1)[-1].lower()
    if action in {"dologin", "login"}:
        return login(request)
    raise CompatError("该登录操作尚未接入：" + endpoint)
