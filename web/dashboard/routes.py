"""Admin dashboard — web panel for managing connected groups."""

import hmac
import logging
from html import escape
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from core.auth import (
    is_authenticated, set_auth_cookie, clear_auth_cookie, get_dashboard_password,
    get_csrf_token, set_csrf_cookie, verify_csrf_token,
    login_retry_after, record_login_failure, record_login_success,
)
from core.admin_key import disconnect_admin_key
from core.config import settings as app_config  # «settings» здесь — схема настроек групп
from core.key_status import check_group_keys
from database.service import (
    get_all_active_groups, get_group, get_setting, set_setting,
    deactivate_group, get_content_sources, get_post_analytics,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _connect_group(request: Request) -> str:
    value = request.query_params.get("connect_group", "")
    return value if value.isascii() and value.isdigit() and 0 < len(value) <= 12 and int(value) else ""


def _group_query(request: Request) -> str:
    gid = _connect_group(request)
    return f"?connect_group={gid}" if gid else ""


def _require_auth(request: Request):
    """Returns RedirectResponse to login if not authenticated, else None."""
    if not is_authenticated(request):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Войдите заново"}, 401)
        return RedirectResponse("/dashboard/login", status_code=303)
    return None


def _csrf_field(request: Request) -> str:
    """Generate a hidden CSRF input field for forms."""
    token = get_csrf_token(request)
    return f'<input type="hidden" name="_csrf" value="{token}">'


# ─── Simplified settings: 3 user-facing settings ───────────────────────────
#
# The old SETTINGS_SCHEMA had 7 sections with 25+ fields.
# Now: 3 simple settings that any group owner can understand.
# Everything else is managed by the AI agent through chat.

SETTINGS_SCHEMA = [
    {
        "title": "Основные настройки",
        "icon": "",
        "settings": [
            {
                "key": "group_description",
                "label": "О чём группа",
                "description": "Бот подстраивает свой стиль, контент и модерацию под тематику группы",
                "type": "textarea",
                "default": "",
                "placeholder": "Например: Игровое сообщество по Minecraft для русскоязычных игроков",
            },
            {
                "key": "moderation_level",
                "label": "Уровень модерации",
                "description": "Насколько строго бот удаляет комментарии",
                "type": "select",
                "options": [
                    ("1", "1 — Минимальный (только мат и угрозы)"),
                    ("2", "2 — Легкий (мат и оскорбления)"),
                    ("3", "3 — Средний (+ спам и ссылки)"),
                    ("4", "4 — Строгий (+ негатив)"),
                    ("5", "5 — Максимальный (всё подозрительное)"),
                ],
                "default": "3",
            },
            {
                "key": "autopost_enabled",
                "label": "Автопостинг",
                "description": "Бот сам находит контент и публикует посты по теме группы",
                "type": "toggle",
                "default": "false",
            },
        ],
    },
]


SETTINGS_SCHEMA.extend(
    [
        dict(
            title="ИИ-профиль группы",
            icon="",
            settings=[
                dict(
                    key="ai_faq",
                    label="Ответы на частые вопросы",
                    description="База знаний для ЛС и комментариев",
                    type="textarea",
                    default="",
                ),
                dict(
                    key="reply_to_comments",
                    label="Ответы на комментарии",
                    description="Не влияет на модерацию",
                    type="toggle",
                    default="true",
                ),
            ],
        ),
        dict(
            title="Автопостинг",
            icon="",
            settings=[
                dict(
                    key="content_verbatim",
                    label="Публиковать дословно",
                    description="Заголовок, текст источника и ссылка без пересказа",
                    type="toggle",
                    default="false",
                ),
                dict(
                    key="autopost_interval_hours",
                    label="Интервал в часах",
                    description="Между публикациями из источников, от 1 до 720",
                    type="text",
                    default="6",
                ),
                dict(
                    key="content_max_age_days",
                    label="Возраст материала в днях",
                    description="0 отключает проверку возраста",
                    type="text",
                    default="14",
                ),
            ],
        ),
    ]
)


def valid_setting(key, value):
    field = next((f for section in SETTINGS_SCHEMA for f in section["settings"] if f["key"] == key), None)
    if not field or len(value) > 4000:
        return False
    if field["type"] == "toggle":
        return value in ("true", "false")
    if field["type"] == "select":
        return value in dict(field["options"])
    if key in ("autopost_interval_hours", "content_max_age_days"):
        return (
            value.isdecimal()
            and len(value) <= 4
            and (1 if key == "autopost_interval_hours" else 0) <= int(value) <= 720
        )
    return True


def _base_html(title: str, content: str) -> str:
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — VKAdmin</title>
<style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #f0f2f5; color: #333; line-height: 1.5; }}
    .container {{ max-width: 780px; margin: 0 auto; padding: 20px; }}

    .header {{ background: linear-gradient(135deg, #1976d2, #1565c0); color: white; padding: 24px; margin-bottom: 20px; border-radius: 12px; }}
    .header h1 {{ font-size: 1.4rem; font-weight: 700; }}
    .header p {{ opacity: 0.85; margin-top: 4px; font-size: 0.9rem; }}

    .card {{ background: white; border-radius: 12px; padding: 24px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.08); }}
    .card-title {{ font-size: 1.1rem; font-weight: 700; margin-bottom: 16px; display: flex; align-items: center; gap: 8px; }}

    .btn {{ display: inline-block; padding: 10px 20px; background: #1976d2; color: white; text-decoration: none; border-radius: 8px; border: none; cursor: pointer; font-size: 0.95rem; font-weight: 500; transition: background 0.15s; }}
    .btn:hover {{ background: #1565c0; }}
    .btn-danger {{ background: #d32f2f; }}
    .btn-danger:hover {{ background: #c62828; }}
    .btn-sm {{ padding: 7px 16px; font-size: 0.85rem; }}
    .btn-outline {{ background: transparent; color: #1976d2; border: 1.5px solid #1976d2; }}
    .btn-outline:hover {{ background: #e3f2fd; }}

    .group-card {{ display: flex; justify-content: space-between; align-items: center; }}
    .group-info h3 {{ font-size: 1.05rem; margin-bottom: 2px; }}
    .group-info p {{ font-size: 0.85rem; color: #888; }}
    .group-actions {{ display: flex; gap: 8px; align-items: center; }}

    .badge {{ display: inline-block; padding: 2px 10px; border-radius: 12px; font-size: 0.8rem; font-weight: 500; }}
    .badge-green {{ background: #e8f5e9; color: #2e7d32; }}

    /* Settings */
    .setting {{ padding: 16px 0; border-bottom: 1px solid #f0f0f0; }}
    .setting:last-child {{ border-bottom: none; }}
    .setting-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }}
    .setting-info {{ flex: 1; }}
    .setting-label {{ font-weight: 600; font-size: 0.95rem; }}
    .setting-desc {{ font-size: 0.82rem; color: #888; margin-top: 2px; }}
    .setting-control {{ flex-shrink: 0; min-width: 200px; }}

    input[type="text"], textarea, select {{
        width: 100%; padding: 8px 12px; border: 1.5px solid #e0e0e0; border-radius: 8px;
        font-size: 0.9rem; font-family: inherit; transition: border-color 0.15s; background: #fafafa;
    }}
    input[type="text"]:focus, textarea:focus, select:focus {{
        outline: none; border-color: #1976d2; background: white;
    }}
    textarea {{ resize: vertical; min-height: 70px; }}
    select {{ cursor: pointer; }}

    /* Toggle switch */
    .toggle {{ position: relative; display: inline-block; width: 48px; height: 26px; }}
    .toggle input {{ opacity: 0; width: 0; height: 0; }}
    .toggle-slider {{
        position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0;
        background: #ccc; border-radius: 26px; transition: 0.2s;
    }}
    .toggle-slider:before {{
        content: ""; position: absolute; height: 20px; width: 20px; left: 3px; bottom: 3px;
        background: white; border-radius: 50%; transition: 0.2s;
    }}
    .toggle input:checked + .toggle-slider {{ background: #4caf50; }}
    .toggle input:checked + .toggle-slider:before {{ transform: translateX(22px); }}

    .save-btn {{
        margin-top: 4px; padding: 5px 14px; font-size: 0.8rem; background: #4caf50;
        color: white; border: none; border-radius: 6px; cursor: pointer; display: none;
    }}
    .save-btn:hover {{ background: #43a047; }}
    .save-btn.show {{ display: inline-block; }}

    .flash {{ padding: 12px 16px; border-radius: 8px; margin-bottom: 16px; font-size: 0.9rem; }}
    .flash-success {{ background: #e8f5e9; color: #2e7d32; border: 1px solid #c8e6c9; }}

    .back {{ color: #1976d2; text-decoration: none; display: inline-flex; align-items: center; gap: 4px; margin-bottom: 16px; font-size: 0.9rem; }}
    .back:hover {{ text-decoration: underline; }}

    .connect-form {{ display: flex; gap: 10px; align-items: flex-end; margin-top: 12px; }}
    .connect-form .form-group {{ flex: 1; margin: 0; }}
    .connect-form label {{ display: block; font-weight: 600; margin-bottom: 4px; font-size: 0.9rem; }}
    .hint {{ margin-top: 8px; font-size: 0.8rem; color: #aaa; }}

    /* Sources table */
    .source-table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
    .source-table th {{ text-align: left; font-size: 0.8rem; color: #999; font-weight: 500; padding: 6px 8px; border-bottom: 2px solid #f0f0f0; }}
    .source-table td {{ padding: 10px 8px; border-bottom: 1px solid #f5f5f5; font-size: 0.9rem; vertical-align: middle; }}
    .source-table tr:last-child td {{ border-bottom: none; }}
    .source-url {{ color: #1976d2; word-break: break-all; }}
    .source-type {{ display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.78rem; font-weight: 500; }}
    .source-type-rss {{ background: #fff3e0; color: #e65100; }}
    .source-type-vk {{ background: #e3f2fd; color: #1565c0; }}
    .source-type-api {{ background: #f3e5f5; color: #7b1fa2; }}
    .source-type-web {{ background: #e0f2f1; color: #00695c; }}
    .source-empty {{ text-align: center; padding: 24px; color: #bbb; font-size: 0.9rem; }}
    .source-add {{ display: flex; gap: 8px; align-items: flex-end; margin-top: 16px; flex-wrap: wrap; }}
    .source-add .form-group {{ margin: 0; }}
    .source-fetched {{ font-size: 0.78rem; color: #aaa; }}
    .btn-delete {{ background: none; border: none; color: #d32f2f; cursor: pointer; font-size: 0.85rem; padding: 4px 8px; border-radius: 4px; }}
    .btn-delete:hover {{ background: #ffebee; }}

    /* Wall stats */
    .stat-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }}
    .stat-item {{ background: #f5f8fc; border-radius: 10px; padding: 12px; text-align: center; }}
    .stat-value {{ font-size: 1.35rem; font-weight: 700; color: #1565c0; }}
    .stat-label {{ font-size: 0.78rem; color: #888; }}
    @media (max-width: 520px) {{ .stat-grid {{ grid-template-columns: repeat(2, 1fr); }} }}

    .toast {{
        position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%);
        background: #2e7d32; color: white; padding: 12px 28px; border-radius: 10px;
        font-size: 0.95rem; font-weight: 500; z-index: 9999; opacity: 0;
        transition: opacity 0.3s; pointer-events: none; box-shadow: 0 4px 12px rgba(0,0,0,0.15);
    }}
    .toast.show {{ opacity: 1; }}
</style>
<script>
function showToast(msg) {{
    var t = document.getElementById('toast');
    if (!t) return;
    t.textContent = msg || 'Сохранено';
    t.classList.add('show');
    setTimeout(function(){{ t.classList.remove('show'); }}, 2000);
}}
function ajaxSubmit(form) {{
    var data = new FormData(form);
    fetch(form.action, {{
        method: 'POST',
        body: data,
        headers: {{'X-Requested-With': 'XMLHttpRequest'}}
    }}).then(function(r) {{
        if (r.ok && !r.redirected) showToast();
        else showToast('Ошибка');
    }}).catch(function() {{ showToast('Ошибка сети'); }});
    return false;
}}
</script>
</head>
<body><div id="toast" class="toast"></div><div class="container">{content}</div></body></html>"""


# ─── Login / Logout ──────────────────────────────────────────────────────────

@router.get("/dashboard/login")
async def login_page(request: Request):
    if is_authenticated(request):
        return RedirectResponse("/dashboard" + _group_query(request), status_code=303)

    error = request.query_params.get("error", "")
    error_messages = {
        "1": "Неверный пароль",
        "csrf": "Форма устарела — страница обновлена, попробуйте ещё раз",
        "locked": "Слишком много попыток входа. Подождите 15 минут.",
    }
    error_text = error_messages.get(error, "")
    error_html = f'<p style="color:#d32f2f;margin-bottom:12px;">{error_text}</p>' if error_text else ""

    content = f"""
    <div style="max-width:380px;margin:80px auto;">
        <div class="header" style="text-align:center;">
            <h1>VKAdmin</h1>
            <p>Панель управления</p>
        </div>
        {error_html}
        <div class="card">
            <form method="POST" action="/dashboard/login{_group_query(request)}">
                <input type="hidden" name="_csrf" value="{get_csrf_token(request)}">
                <div class="form-group" style="margin-bottom:16px;">
                    <label style="display:block;font-weight:600;margin-bottom:6px;">Пароль</label>
                    <input type="password" name="password" placeholder="Введите пароль..." required autofocus
                           style="width:100%;padding:10px 14px;border:1.5px solid #e0e0e0;border-radius:8px;font-size:1rem;">
                </div>
                <button type="submit" class="btn" style="width:100%;">Войти</button>
            </form>
            <p class="hint" style="margin-top:12px;text-align:center;">Пароль задаётся в .env как DASHBOARD_PASSWORD</p>
        </div>
    </div>
    """
    response = HTMLResponse(_base_html("Вход", content))
    set_csrf_cookie(response, get_csrf_token(request))
    return response


@router.post("/dashboard/login")
async def login_submit(request: Request):
    query = _group_query(request)
    retry = "/dashboard/login" + (query + "&" if query else "?") + "error="
    if login_retry_after(request):
        return RedirectResponse(retry + "locked", status_code=303)
    if not await verify_csrf_token(request):
        return RedirectResponse(retry + "csrf", status_code=303)
    form = await request.form()
    password = str(form.get("password", ""))

    if get_dashboard_password() and hmac.compare_digest(password.encode(), get_dashboard_password().encode()):
        record_login_success(request)
        response = RedirectResponse("/dashboard" + query, status_code=303)
        set_auth_cookie(response)
        return response

    record_login_failure(request)
    return RedirectResponse(retry + "1", status_code=303)


@router.get("/dashboard/logout")
async def logout(request: Request):
    response = RedirectResponse("/dashboard/login", status_code=303)
    clear_auth_cookie(response, request)
    return response


# ─── Dashboard home ─────────────────────────────────────────────────────────

@router.get("/dashboard")
async def dashboard_home(request: Request):
    redirect = _require_auth(request)
    if redirect:
        return redirect

    csrf = _csrf_field(request)
    csrf_token = get_csrf_token(request)

    groups = await get_all_active_groups()

    if not groups:
        content = f"""
        <div class="header">
            <h1>VKAdmin</h1>
            <p>AI-администратор для групп ВКонтакте</p>
        </div>
        <div class="card">
            <div class="card-title">Подключите группу</div>
            <p style="margin-bottom:12px; color:#666;">Введите ID группы, и бот начнёт работать автоматически.</p>
            <form action="/api/vk/oauth" method="GET" class="connect-form"
                  onsubmit="location.href='/api/vk/oauth?group_ids='+encodeURIComponent(this.group_ids.value.trim());return false;">
                <div class="form-group">
                    <label>ID, короткое имя или ссылка</label>
                    <input type="text" name="group_ids" value="{_connect_group(request)}" placeholder="236517033 или vk.com/plgames" required>
                </div>
                <button type="submit" class="btn">Подключить</button>
            </form>
            <p class="hint">Подойдёт числовой ID, короткое имя или ссылка на группу ВК</p>
        </div>
        """
        response = HTMLResponse(_base_html("Панель управления", content))
        set_csrf_cookie(response, csrf_token)
        return response

    groups_html = ""
    for g in groups:
        name = escape(g.group_name or f"Группа {g.group_id}")
        # Пустой confirmation_code = подключение не завершилось (VK выдал
        # отозванный токен): бот в такой группе мёртв, честно показываем это
        # и предлагаем переподключить вместо зелёного «Работает».
        if g.callback_state == "configured":
            status_badge = '<span class="badge badge-green">Callback настроен</span>'
            reconnect_btn = ""
        else:
            status_badge = (
                '<span class="badge" style="background:#fdecea;color:#c62828;">Проверьте Callback</span>'
            )
            reconnect_btn = (f'<a href="/api/vk/oauth?group_ids={g.group_id}" '
                             'class="btn btn-sm">Переподключить</a>')
        groups_html += f"""
        <div class="card">
            <div class="group-card">
                <div class="group-info">
                    <h3>{name}</h3>
                    <p>ID: {g.group_id} &nbsp; {status_badge}</p>
                </div>
                <div class="group-actions">
                    {reconnect_btn}
                    <a href="/dashboard/group/{g.group_id}" class="btn btn-sm">Настроить</a>
                    <form method="POST" action="/dashboard/group/{g.group_id}/disconnect"
                          onsubmit="return confirm('Отключить бота от этой группы?');">
                        {csrf}
                        <button type="submit" class="btn btn-danger btn-sm">Отключить</button>
                    </form>
                </div>
            </div>
        </div>
        """

    content = f"""
    <div class="header">
        <h1>VKAdmin</h1>
        <p>AI-администратор для групп ВКонтакте</p>
    </div>
    {groups_html}
    <div class="card">
        <div class="card-title">Подключить ещё группу</div>
        <form action="/api/vk/oauth" method="GET" class="connect-form"
              onsubmit="location.href='/api/vk/oauth?group_ids='+encodeURIComponent(this.group_ids.value.trim());return false;">
            <div class="form-group">
                <label>ID, короткое имя или ссылка</label>
                <input type="text" name="group_ids" value="{_connect_group(request)}" placeholder="236517033 или vk.com/plgames" required>
            </div>
            <button type="submit" class="btn btn-outline btn-sm">Подключить</button>
        </form>
        <p class="hint">Подойдёт числовой ID, короткое имя или ссылка на группу</p>
    </div>
    """
    response = HTMLResponse(_base_html("Панель управления", content))
    set_csrf_cookie(response, csrf_token)
    return response


# ─── Group settings page ────────────────────────────────────────────────────

@router.get("/dashboard/group/{group_id}")
async def group_settings_page(request: Request, group_id: int):
    redirect = _require_auth(request)
    if redirect:
        return redirect

    group = await get_group(group_id)
    if not group:
        return HTMLResponse(
            _base_html("Ошибка", '<div class="card"><p>Группа не найдена</p></div>'),
            status_code=404,
        )

    csrf = _csrf_field(request)
    csrf_token = get_csrf_token(request)

    # ── 3 simple settings ──
    sections_html = ""
    for section in SETTINGS_SCHEMA:
        items_html = ""
        for s in section["settings"]:
            key = s["key"]
            current_value = await get_setting(group_id, key, s.get("default", ""))
            control = _render_control(group_id, s, current_value, csrf)
            items_html += f"""
            <div class="setting">
                <div class="setting-header">
                    <div class="setting-info">
                        <div class="setting-label">{s['label']}</div>
                        <div class="setting-desc">{s['description']}</div>
                    </div>
                    <div class="setting-control">
                        {control}
                    </div>
                </div>
            </div>
            """

        sections_html += f"""
        <div class="card">
            <div class="card-title">{section['icon']} {section['title']}</div>
            {items_html}
        </div>
        """

    # ── Status card ──
    onboarding = await get_setting(group_id, "onboarding_complete", "false")
    ai_desc = await get_setting(group_id, "ai_group_description", "")
    sources = await get_content_sources(group_id)
    autopost = (await get_setting(group_id, "autopost_enabled", "false")).lower() == "true"

    status_items = []
    if onboarding == "true":
        status_items.append('<span style="color:#2e7d32;">Онбординг пройден</span>')
    else:
        status_items.append('<span style="color:#e65100;">Напишите боту в ЛС для настройки</span>')
    if ai_desc:
        status_items.append('<span style="color:#2e7d32;">ИИ настроен</span>')
    else:
        status_items.append('<span style="color:#999;">ИИ: ожидает настройки</span>')
    status_items.append(f'Источников контента: {len(sources)}')
    status_items.append(f'Автопостинг: {"включён" if autopost else "выключен"}')

    status_html = f"""
    <div class="card">
        <div class="card-title">Статус бота</div>
        <div style="display:flex;flex-direction:column;gap:6px;font-size:0.9rem;">
            {''.join(f'<div>{item}</div>' for item in status_items)}
        </div>
    </div>
    """

    from database.service import unresolved

    keys_html = await _render_keys_card(group_id, csrf)
    keys_html += await _needs_review(group_id, csrf)
    for case in await unresolved(group_id):
        keys_html += f"""<div class="card">Обращение #{case.id} от {escape(case.user_name)} · {escape(case.reason)}
            <form method="post" action="/dashboard/group/{group_id}/resolve/{case.id}">{csrf}
            <button type="submit" class="btn btn-sm">Закрыть обращение</button></form></div>"""
    stats_html = await _render_wall_stats(group_id, csrf, request.query_params.get("stats", ""))

    # ── Hint card ──
    hint_html = """
    <div class="card" style="background:#f8f9fa;border:1px dashed #ccc;">
        <div class="card-title" style="font-size:0.95rem;">Как управлять ботом</div>
        <p style="font-size:0.88rem;color:#666;line-height:1.6;">
            Напишите боту в личные сообщения группы на обычном языке:
        </p>
        <ul style="font-size:0.88rem;color:#555;margin:8px 0 0 20px;line-height:1.8;">
            <li>«Напиши пост про обновление игры»</li>
            <li>«Забань спамера 12345»</li>
            <li>«Следи за этим RSS: https://...»</li>
            <li>«Как дела в группе?» — статистика</li>
            <li>«Позови меня, если спросят про оплату»</li>
        </ul>
        <p style="font-size:0.82rem;color:#999;margin-top:10px;">
            Бот понимает естественный язык. Не нужно запоминать команды.
        </p>
    </div>
    """

    name = escape(group.group_name or f"Группа {group_id}")
    content = f"""
    <a href="/dashboard" class="back">&larr; Назад</a>
    <div class="header">
        <h1>{name}</h1>
        <p>ID: {group_id}</p>
    </div>
    {status_html}
    {keys_html}
    {stats_html}
    {sections_html}
    {hint_html}
    """
    response = HTMLResponse(_base_html(name, content))
    set_csrf_cookie(response, csrf_token)
    return response


def _admin_key_actions(group_id: int, state: str, csrf: str) -> str:
    """Личный ключ подключается кнопкой (VK OAuth), а не через консоль.
    csrf — готовое скрытое поле из _csrf_field, вставляется как есть."""
    if state == "ok":
        return (
            f'<form method="POST" action="/dashboard/group/{group_id}/admin-key/disconnect" '
            f'style="margin-top:6px;">'
            f'{csrf}'
            f'<button type="submit" class="btn btn-sm" style="background:#c62828;">Отключить</button>'
            f'</form>'
        )
    extra = _admin_key_actions(group_id, "ok", csrf) if state == "fail" else ""
    label = "Подключить заново" if state == "fail" else "Подключить"
    # VK ID нашему приложению даёт только базовые права (25.09.2026) — ключ
    # с wall/photos/groups выдаёт мини-приложение (кнопка «🔑» на первом экране).
    if app_config.VK_MINIAPP_ID:
        href = f"https://vk.com/app{app_config.VK_MINIAPP_ID}"
        return extra + (
            f'<div style="margin-top:6px;"><a href="{href}" target="_blank" rel="noopener" '
            f'class="btn btn-sm">{label} в мини-приложении</a></div>'
        )
    return extra + (
        f'<div style="margin-top:6px;"><a href="/api/vk/admin-oauth" class="btn btn-sm">{label}</a></div>'
    )


async def _render_keys_card(group_id: int, csrf: str) -> str:
    """Карточка «Ключи и доступы»: каждый ключ проверен живым запросом к VK,
    рядом — где его взять. Чтобы не вспоминать при каждой поломке."""
    icons = {"ok": "✅", "fail": "❌", "missing": "⚠️", "off": "⚪"}
    rows = ""
    for s in await check_group_keys(group_id):
        actions = _admin_key_actions(group_id, s.state, csrf) if s.key == "admin" else ""
        rows += (
            f'<tr data-key="{s.key}" data-state="{s.state}">'
            f'<td>{icons.get(s.state, "")}</td>'
            f'<td><b>{escape(s.title)}</b><div class="source-fetched">{escape(s.purpose)}</div></td>'
            f'<td>{escape(s.detail)}<div class="source-fetched">Где взять: {escape(s.where)}</div>{actions}</td>'
            f'</tr>'
        )
    return f"""
    <div class="card">
        <div class="card-title">Ключи и доступы</div>
        <div style="overflow-x:auto;">
            <table class="source-table">{rows}</table>
        </div>
        <p class="hint">Проверено запросом к VK при открытии страницы.</p>
    </div>
    """


async def _render_wall_stats(group_id: int, csrf: str, flash: str = "") -> str:
    """Карточка «Статистика стены»: лайки/комментарии/репосты/просмотры
    последних постов (из post_analytics, собирается раз в час)."""
    posts = await get_post_analytics(group_id, limit=20)

    flash_html = ""
    if flash == "ok":
        flash_html = '<div class="flash flash-success">Статистика обновлена</div>'
    elif flash == "fail":
        flash_html = ('<div class="flash" style="background:#fdecea;color:#c62828;">'
                      'VK не отдал стену — подробности в журнале сервиса</div>')

    refresh_form = f"""
        <form method="POST" action="/dashboard/group/{group_id}/analytics/refresh" style="margin:0;">
            {csrf}
            <button type="submit" class="btn btn-outline btn-sm">Обновить сейчас</button>
        </form>"""

    if not posts:
        body = ('<p style="color:#888;font-size:0.9rem;">Статистика ещё не собрана — '
                'она обновляется раз в час. Нажмите «Обновить сейчас», чтобы собрать сразу.</p>')
    else:
        totals = {
            "likes": sum(p.likes or 0 for p in posts),
            "comments": sum(p.comments or 0 for p in posts),
            "reposts": sum(p.reposts or 0 for p in posts),
            "views": sum(p.views or 0 for p in posts),
        }
        labels = {"likes": "Лайков", "comments": "Комментариев",
                  "reposts": "Репостов", "views": "Просмотров"}
        grid = "".join(
            f'<div class="stat-item"><div class="stat-value" data-stat="{k}">{v}</div>'
            f'<div class="stat-label">{labels[k]}</div></div>'
            for k, v in totals.items()
        )
        rows = ""
        for p in posts:
            date = p.published_at.strftime("%d.%m.%Y %H:%M") if p.published_at else "—"
            url = f"https://vk.com/wall-{group_id}_{p.vk_post_id}"
            rows += (
                f'<tr><td><a class="source-url" href="{url}" target="_blank" rel="noopener">'
                f'#{p.vk_post_id}</a><div class="source-fetched">{date}</div></td>'
                f'<td>👍 {p.likes or 0}</td><td>💬 {p.comments or 0}</td>'
                f'<td>🔁 {p.reposts or 0}</td><td>👁 {p.views or 0}</td></tr>'
            )
        checked = max((p.last_checked_at for p in posts if p.last_checked_at), default=None)
        checked_txt = f"Обновлено: {checked.strftime('%d.%m.%Y %H:%M')} UTC" if checked else ""
        body = f"""
        <div class="stat-grid">{grid}</div>
        <div style="overflow-x:auto;">
            <table class="source-table">
                <tr><th>Пост</th><th>Лайки</th><th>Комм.</th><th>Репосты</th><th>Просмотры</th></tr>
                {rows}
            </table>
        </div>
        <p class="hint">Последние {len(posts)} постов. {checked_txt}</p>"""

    return f"""
    <div class="card">
        <div class="card-title" style="justify-content:space-between;">
            <span>Статистика стены</span>{refresh_form}
        </div>
        {flash_html}
        {body}
    </div>
    """


def _render_control(group_id: int, setting: dict, current_value: str, csrf: str = "") -> str:
    """Render the appropriate input control for a setting."""
    key = setting["key"]
    stype = setting.get("type", "text")

    if stype == "toggle":
        checked = "checked" if current_value.lower() == "true" else ""
        return f"""
        <form method="POST" action="/dashboard/group/{group_id}/settings" onsubmit="return ajaxSubmit(this)" style="display:flex;align-items:center;justify-content:flex-end;gap:8px;">
            {csrf}
            <input type="hidden" name="key" value="{key}">
            <input type="hidden" name="value" value="false">
            <label class="toggle">
                <input type="checkbox" name="value" value="true" {checked}
                       onchange="ajaxSubmit(this.form)">
                <span class="toggle-slider"></span>
            </label>
        </form>
        """

    if stype == "select":
        options = setting.get("options", [])
        opts_html = ""
        for val, label in options:
            selected = "selected" if val == current_value else ""
            opts_html += f'<option value="{val}" {selected}>{label}</option>'
        return f"""
        <form method="POST" action="/dashboard/group/{group_id}/settings" onsubmit="return ajaxSubmit(this)">
            {csrf}
            <input type="hidden" name="key" value="{key}">
            <select name="value" onchange="ajaxSubmit(this.form)" style="cursor:pointer;">
                {opts_html}
            </select>
        </form>
        """

    if stype == "textarea":
        placeholder = setting.get("placeholder", "")
        return f"""
        <form method="POST" action="/dashboard/group/{group_id}/settings" onsubmit="return ajaxSubmit(this)">
            {csrf}
            <input type="hidden" name="key" value="{key}">
            <textarea name="value" placeholder="{escape(placeholder)}"
                      onfocus="this.nextElementSibling.classList.add('show')">{escape(current_value)}</textarea>
            <button type="submit" class="save-btn">Сохранить</button>
        </form>
        """

    # text
    placeholder = setting.get("placeholder", "")
    return f"""
    <form method="POST" action="/dashboard/group/{group_id}/settings" onsubmit="return ajaxSubmit(this)">
        {csrf}
        <input type="hidden" name="key" value="{key}">
        <input type="text" name="value" value="{escape(current_value, quote=True)}" placeholder="{escape(placeholder, quote=True)}"
               onfocus="this.nextElementSibling.classList.add('show')">
        <button type="submit" class="save-btn">Сохранить</button>
    </form>
    """


# ─── Actions ─────────────────────────────────────────────────────────────────

@router.post("/dashboard/group/{group_id}/settings")
async def update_group_setting(request: Request, group_id: int):
    redirect = _require_auth(request)
    if redirect:
        return redirect
    if not await verify_csrf_token(request):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Обновите страницу"}, 403)
        return RedirectResponse(f"/dashboard/group/{group_id}", status_code=303)
    form = await request.form()
    key = str(form.get("key", "")).strip()

    # For toggles with checkbox: if unchecked, hidden input sends "false"
    # if checked, checkbox sends "true" (overrides hidden)
    values = form.getlist("value")
    value = values[-1] if values else ""
    value = str(value).strip()

    if not await get_group(group_id) or not valid_setting(key, value):
        return JSONResponse({"error": "Проверьте группу и значение"}, 400)
    await set_setting(group_id, key, value)

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JSONResponse({"ok": True})

    return RedirectResponse(f"/dashboard/group/{group_id}?msg=saved", status_code=303)


@router.post("/dashboard/group/{group_id}/admin-key/disconnect")
async def disconnect_group_admin_key(request: Request, group_id: int):
    redirect = _require_auth(request)
    if redirect:
        return redirect
    if not await verify_csrf_token(request):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Обновите страницу"}, 403)
        return RedirectResponse(f"/dashboard/group/{group_id}", status_code=303)
    await disconnect_admin_key(group_id)
    return RedirectResponse(f"/dashboard/group/{group_id}?msg=saved", status_code=303)


@router.post("/dashboard/group/{group_id}/analytics/refresh")
async def refresh_group_analytics(request: Request, group_id: int):
    redirect = _require_auth(request)
    if redirect:
        return redirect
    if not await verify_csrf_token(request):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Обновите страницу"}, 403)
        return RedirectResponse(f"/dashboard/group/{group_id}", status_code=303)
    if not await get_group(group_id):
        return RedirectResponse("/dashboard", status_code=303)
    from tasks import analytics
    result = await analytics.collect_group_analytics(group_id)
    status = "ok" if result.ok else "fail"
    return RedirectResponse(f"/dashboard/group/{group_id}?stats={status}", status_code=303)


@router.post("/dashboard/group/{group_id}/disconnect")
async def disconnect_group(request: Request, group_id: int):
    redirect = _require_auth(request)
    if redirect:
        return redirect
    if not await verify_csrf_token(request):
        return RedirectResponse("/dashboard", status_code=303)
    await deactivate_group(group_id)
    return RedirectResponse("/dashboard", status_code=303)


@router.post("/dashboard/group/{group_id}/resolve/{case_id}")
async def close_case(request: Request, group_id: int, case_id: int):
    from database.engine import async_session
    from database.models import Escalation
    from sqlalchemy import update

    if not is_authenticated(request) or not await verify_csrf_token(request):
        return JSONResponse({"error": "Нет доступа"}, 403)
    async with async_session.begin() as s:
        await s.execute(
            update(Escalation)
            .where(Escalation.group_id == group_id, Escalation.id == case_id)
            .values(resolved=True)
        )
    return RedirectResponse(f"/dashboard/group/{group_id}", 303)


async def _needs_review(group_id, csrf):
    from database.engine import async_session
    from database.models import ScheduledPost, SuggestedPost, CallbackEvent
    from sqlalchemy import select, func

    result = []
    async with async_session() as s:
        for model, kind, label in (
            (ScheduledPost, "post", "Публикация"),
            (SuggestedPost, "suggestion", "Предложение"),
        ):
            rows = await s.scalars(
                select(model)
                .where(model.group_id == group_id, model.status == "uncertain")
                .order_by(model.id)
                .limit(50)
            )
            for row in rows:
                result.append(f"""<div class="card">{label} #{row.id}. Проверьте стену VK.
                    <p style="white-space:pre-wrap;overflow-wrap:anywhere">{escape(row.text)}</p>
                    <form method="post" action="/dashboard/group/{group_id}/reconcile/{kind}/{row.id}">
                    {csrf}<input name="vk_post_id" type="number" min="1" placeholder="ID на стене VK">
                    <button class="btn btn-sm" name="result" value="published">Отметить опубликованным</button>
                    <button class="btn btn-sm" name="result" value="cancelled">Закрыть без повтора</button>
                    </form></div>""")
        count = await s.scalar(
            select(func.count())
            .select_from(CallbackEvent)
            .where(CallbackEvent.group_id == group_id, CallbackEvent.status == "uncertain")
        )
        if count:
            result.append(
                f'<div class="card">Событий VK с неизвестным результатом — {count}. Проверьте журнал.</div>'
            )
    return "".join(result)


@router.post("/dashboard/group/{group_id}/reconcile/{kind}/{row_id}")
async def reconcile(request: Request, group_id: int, kind: str, row_id: int):
    from database.engine import async_session
    from database.models import ScheduledPost, SuggestedPost
    from sqlalchemy import update
    from datetime import datetime, timezone

    if not is_authenticated(request) or not await verify_csrf_token(request):
        return JSONResponse({"error": "Нет доступа"}, 403)
    form = await request.form()
    model = {"post": ScheduledPost, "suggestion": SuggestedPost}.get(kind)
    status = form.get("result")
    if not model or status not in {"published", "cancelled"}:
        return JSONResponse({"error": "Проверьте действие"}, 400)
    values = {"status": status}
    if status == "published":
        try:
            pid = int(form.get("vk_post_id", ""))
            if not 0 < pid < 2**63:
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "Укажите ID публикации"}, 400)
        values["vk_post_id"] = pid
    if kind == "suggestion":
        values["reviewed_at"] = datetime.now(timezone.utc)
    async with async_session.begin() as s:
        await s.execute(
            update(model)
            .where(model.id == row_id, model.group_id == group_id, model.status == "uncertain")
            .values(**values)
        )
    return RedirectResponse(f"/dashboard/group/{group_id}", 303)
