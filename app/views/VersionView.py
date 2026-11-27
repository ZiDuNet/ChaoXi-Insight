from app.views.ViewsBase import *
from django.shortcuts import render
from framework.settings import PROJECT_VERSION, PROJECT_FLAG
from app.utils.LanguageUtils import GSettingsLanguages


def index(request):
    context = {
        "project_version": PROJECT_VERSION,
        "project_flag": PROJECT_FLAG,
    }
    return render(request, 'app/version/index.html', context)


def api_openCheckVersion(request):
    lang = f_parseRequestLang(request)
    info = {
        "historyVersionUrl": GSettingsLanguages.get(lang, {}).get("oem", {}).get('check_version_download_url', ''),
        "offline": True,
    }

    if request.method == 'GET':
        msg = LANG_VIEWS_T(request, "version_offline_mode")
    else:
        msg = LANG_VIEWS_T(request, "msg_method_not_supported")

    res = {
        "code": 0,
        "msg": msg,
        "info": info
    }
    return f_responseJson(res)
