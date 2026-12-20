"""VK Mini App — admin panel inside VK iframe."""

from core.operations import reserve, finish, parse_future, digest
from core.text_guard import is_delivery_error, is_publishable
import logging
import time
from html import escape
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from core.config import settings
from core.vk_auth import verify_vk_launch_params, create_miniapp_token, verify_miniapp_token
from database.service import (
    get_group, get_groups_by_admin, get_setting, set_setting,
    get_content_sources, add_content_source, delete_content_source,
    get_content_tasks, create_content_task, delete_content_task,
)
from web.dashboard.routes import SETTINGS_SCHEMA, valid_setting

# Что админ группы вправе менять через Mini App: ключи из формы настроек.
# Служебные (_last_newsletter_at — суточный лимит рассылки,
# daily_msg_limit, active_model, telegram_* …) отсюда не пишутся.
MINIAPP_SETTING_KEYS = frozenset(s["key"] for section in SETTINGS_SCHEMA for s in section["settings"])

logger = logging.getLogger(__name__)
router = APIRouter()


# ─── Auth helper ──────────────────────────────────────────────────────────────

def _get_auth(request: Request) -> dict | None:
    bearer = request.headers.get("authorization", "")
    if bearer.startswith("Bearer "):
        return verify_miniapp_token(bearer[7:])
    if request.method != "GET" and request.headers.get("origin") != settings.BASE_URL.rstrip("/"):
        return None
    token = request.cookies.get("vkmini")
    return verify_miniapp_token(token) if token else None


def _error_page(msg: str) -> HTMLResponse:
    reopen = ""
    if "истекла" in msg.lower() or "сессия" in msg.lower():
        reopen = """
        <div style="text-align:center;margin-top:12px;">
            <button class="btn" onclick="window.location.reload()">Обновить страницу</button>
        </div>
        """
    return HTMLResponse(_miniapp_html("Ошибка", f"""
        <div class="card" style="text-align:center;padding:24px;">
            <div style="font-size:2rem;margin-bottom:8px;">⚠️</div>
            <p style="color:#d32f2f;font-size:0.95rem;">{msg}</p>
            {reopen}
        </div>
    """), status_code=403)


# ─── HTML template ────────────────────────────────────────────────────────────

def _miniapp_html(title: str, content: str, body_class: str = "") -> str:
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<script src="https://unpkg.com/@vkontakte/vk-bridge/dist/browser.min.js"></script>
<script>
(function() {{
    var attempts = 0;
    function initBridge() {{
        attempts++;
        if (typeof vkBridge !== 'undefined') {{
            vkBridge.send('VKWebAppInit').catch(function() {{}});
        }} else if (attempts < 30) {{
            setTimeout(initBridge, 200);
        }}
    }}
    initBridge();
}})();
</script>
<style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Helvetica Neue', sans-serif; background: #EBEDF0; color: #222; line-height: 1.5; padding: 12px; }}

    .card {{ background: white; border-radius: 10px; padding: 16px; margin-bottom: 10px; }}
    .card-title {{ font-size: 1rem; font-weight: 700; margin-bottom: 12px; display: flex; align-items: center; gap: 6px; }}

    .group-card {{ display: flex; justify-content: space-between; align-items: center; }}
    .group-info h3 {{ font-size: 0.95rem; margin-bottom: 2px; }}
    .group-info p {{ font-size: 0.8rem; color: #888; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 0.75rem; font-weight: 500; }}
    .badge-green {{ background: #e8f5e9; color: #2e7d32; }}

    .btn {{ display: inline-block; padding: 8px 16px; background: #2688EB; color: white; text-decoration: none; border-radius: 8px; border: none; cursor: pointer; font-size: 0.9rem; font-weight: 500; }}
    .btn:hover {{ background: #1f7ad8; }}
    .btn-sm {{ padding: 6px 14px; font-size: 0.82rem; }}
    .btn-danger {{ background: #d32f2f; }}

    .setting {{ padding: 12px 0; border-bottom: 1px solid #f0f0f0; }}
    .setting:last-child {{ border-bottom: none; }}
    .setting-label {{ font-weight: 600; font-size: 0.9rem; }}
    .setting-desc {{ font-size: 0.78rem; color: #888; margin-top: 1px; }}
    .setting-control {{ margin-top: 8px; }}

    input[type="text"], textarea, select {{
        width: 100%; padding: 8px 10px; border: 1.5px solid #e0e0e0; border-radius: 8px;
        font-size: 0.88rem; font-family: inherit; background: #fafafa;
    }}
    input:focus, textarea:focus, select:focus {{ outline: none; border-color: #2688EB; background: white; }}
    textarea {{ resize: vertical; min-height: 60px; }}

    .toggle {{ position: relative; display: inline-block; width: 44px; height: 24px; }}
    .toggle input {{ opacity: 0; width: 0; height: 0; }}
    .toggle-slider {{
        position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0;
        background: #ccc; border-radius: 24px; transition: 0.2s;
    }}
    .toggle-slider:before {{
        content: ""; position: absolute; height: 18px; width: 18px; left: 3px; bottom: 3px;
        background: white; border-radius: 50%; transition: 0.2s;
    }}
    .toggle input:checked + .toggle-slider {{ background: #4caf50; }}
    .toggle input:checked + .toggle-slider:before {{ transform: translateX(20px); }}

    .save-btn {{
        margin-top: 6px; padding: 6px 14px; font-size: 0.8rem; background: #4caf50;
        color: white; border: none; border-radius: 6px; cursor: pointer; display: none;
    }}
    .save-btn.show {{ display: inline-block; }}

    .flash {{ padding: 10px 14px; border-radius: 8px; margin-bottom: 10px; font-size: 0.85rem; }}
    .flash-success {{ background: #e8f5e9; color: #2e7d32; }}

    .back {{ color: #2688EB; text-decoration: none; display: inline-flex; align-items: center; gap: 4px; margin-bottom: 10px; font-size: 0.85rem; }}

    .source-table {{ width: 100%; border-collapse: collapse; margin-top: 10px; }}
    .source-table th {{ text-align: left; font-size: 0.75rem; color: #999; padding: 4px 6px; border-bottom: 2px solid #f0f0f0; }}
    .source-table td {{ padding: 8px 6px; border-bottom: 1px solid #f5f5f5; font-size: 0.85rem; }}
    .source-url {{ color: #2688EB; word-break: break-all; }}
    .source-type {{ display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 0.75rem; font-weight: 500; }}
    .source-type-rss {{ background: #fff3e0; color: #e65100; }}
    .source-type-vk {{ background: #e3f2fd; color: #1565c0; }}
    .source-type-api {{ background: #f3e5f5; color: #7b1fa2; }}
    .source-type-web {{ background: #e0f2f1; color: #00695c; }}
    .source-empty {{ text-align: center; padding: 16px; color: #bbb; font-size: 0.85rem; }}
    .source-add {{ display: flex; gap: 6px; align-items: flex-end; margin-top: 12px; flex-wrap: wrap; }}
    .source-add .form-group {{ margin: 0; }}
    .source-add label {{ font-size: 0.8rem; display: block; margin-bottom: 2px; font-weight: 500; }}
    .btn-delete {{ background: none; border: none; color: #d32f2f; cursor: pointer; font-size: 0.82rem; padding: 3px 6px; }}
    .hint {{ margin-top: 6px; font-size: 0.75rem; color: #aaa; }}

    .toast {{
        position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%);
        background: #2e7d32; color: white; padding: 10px 24px; border-radius: 10px;
        font-size: 0.9rem; font-weight: 500; z-index: 9999; opacity: 0;
        transition: opacity 0.3s; pointer-events: none;
    }}
    .toast.show {{ opacity: 1; }}

    /* Bottom navigation */
    .bottom-nav {{
        position: fixed; bottom: 0; left: 0; right: 0;
        background: white; border-top: 1px solid #e0e0e0;
        display: flex; justify-content: space-around; align-items: center;
        padding: 6px 0 env(safe-area-inset-bottom, 8px); z-index: 100;
    }}
    .nav-item {{
        display: flex; flex-direction: column; align-items: center;
        text-decoration: none; color: #999; font-size: 0.68rem; padding: 4px 12px;
        transition: color 0.15s;
    }}
    .nav-item.active {{ color: #2688EB; }}
    .nav-item span {{ font-size: 1.3rem; line-height: 1; }}
    body.has-nav {{ padding-bottom: 64px; }}

    /* Progress bar */
    .progress-bar {{ background: #e0e0e0; border-radius: 8px; height: 10px; overflow: hidden; }}
    .progress-fill {{ background: linear-gradient(90deg, #2688EB, #42a5f5); height: 100%; border-radius: 8px; transition: width 0.5s; }}

    /* Stat grid */
    .stat-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin: 12px 0; }}
    .stat-item {{ background: #f5f5f5; border-radius: 8px; padding: 12px; text-align: center; }}
    .stat-value {{ font-size: 1.3rem; font-weight: 700; color: #222; }}
    .stat-label {{ font-size: 0.75rem; color: #888; margin-top: 2px; }}

    /* Leaderboard */
    .lb-row {{ display: flex; align-items: center; padding: 10px 12px; border-bottom: 1px solid #f0f0f0; }}
    .lb-row:last-child {{ border-bottom: none; }}
    .lb-rank {{ font-size: 1.1rem; font-weight: 700; width: 32px; text-align: center; color: #888; }}
    .lb-rank.gold {{ color: #f9a825; }}
    .lb-rank.silver {{ color: #90a4ae; }}
    .lb-rank.bronze {{ color: #a1887f; }}
    .lb-info {{ flex: 1; margin-left: 10px; }}
    .lb-name {{ font-size: 0.9rem; font-weight: 600; color: #222; }}
    .lb-stats {{ font-size: 0.75rem; color: #888; }}
    .lb-xp {{ font-size: 0.9rem; font-weight: 700; color: #2688EB; }}
    .lb-me {{ background: #e3f2fd; border-radius: 8px; }}

    /* Shop */
    .shop-card {{
        background: linear-gradient(135deg, #7c4dff, #651fff); color: white;
        border-radius: 12px; padding: 20px; margin-bottom: 10px; position: relative; overflow: hidden;
    }}
    .shop-card.coins {{ background: linear-gradient(135deg, #f9a825, #ff8f00); }}
    .shop-card h3 {{ font-size: 1.1rem; margin-bottom: 4px; }}
    .shop-card p {{ font-size: 0.82rem; opacity: 0.9; margin-bottom: 12px; }}
    .shop-card .price {{ font-size: 1.3rem; font-weight: 700; }}
    .shop-btn {{ background: rgba(255,255,255,0.25); color: white; border: none; border-radius: 8px; padding: 10px 24px; font-size: 0.9rem; font-weight: 600; cursor: pointer; }}
    .shop-btn:hover {{ background: rgba(255,255,255,0.4); }}

    /* Filter tabs */
    .filter-tabs {{ display: flex; gap: 6px; margin-bottom: 12px; overflow-x: auto; }}
    .filter-tab {{
        padding: 6px 14px; border-radius: 16px; border: 1.5px solid #e0e0e0;
        background: white; font-size: 0.8rem; color: #666; cursor: pointer; white-space: nowrap;
        text-decoration: none;
    }}
    .filter-tab.active {{ background: #2688EB; color: white; border-color: #2688EB; }}

    /* Settings tabs */
    .settings-tabs {{ display: flex; gap: 4px; overflow-x: auto; padding: 0 0 8px; margin-bottom: 8px; position: sticky; top: 0; background: #EBEDF0; z-index: 50; }}
    .settings-tab {{
        padding: 8px 14px; border-radius: 10px; font-size: 0.78rem; font-weight: 500;
        background: white; color: #666; cursor: pointer; white-space: nowrap; border: none;
        box-shadow: 0 1px 2px rgba(0,0,0,0.06);
    }}
    .settings-tab.active {{ background: #2688EB; color: white; }}
    .tab-content {{ display: none; }}
    .tab-content.active {{ display: block; }}
</style>
<script>
function showToast(msg) {{
    var t = document.getElementById('toast');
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
<body class="{body_class}"><div id="toast" class="toast"></div>{content}</body></html>"""


def _bottom_nav(active: str, group_id: int = 0, is_admin: bool = False) -> str:
    """Render bottom navigation bar."""
    gid_param = f"?gid={group_id}" if group_id else ""
    items = [
        ("profile", "👤", "Профиль", f"/miniapp/profile{gid_param}"),
        ("leaderboard", "🏆", "Рейтинг", f"/miniapp/leaderboard{gid_param}"),
        ("shop", "🛒", "Магазин", f"/miniapp/shop{gid_param}"),
    ]
    if is_admin and group_id:
        items.append(("settings", "⚙️", "Настройки", f"/miniapp/group/{group_id}"))

    nav = ""
    for key, icon, label, href in items:
        cls = "nav-item active" if key == active else "nav-item"
        nav += f'<a href="{href}" class="{cls}"><span>{icon}</span>{label}</a>'

    return f'<nav class="bottom-nav">{nav}</nav>'


# ─── User pages ──────────────────────────────────────────────────────────────

@router.get("/miniapp/profile")
async def miniapp_profile(request: Request):
    """User profile page — XP, level, stats."""
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла. Откройте приложение заново.")

    vk_user_id = auth["uid"]
    # Группа из подписанного токена важнее ?gid= (иначе чужие лидерборды/профили).
    group_id = int(auth.get("gid") or request.query_params.get("gid", 0))

    if not group_id:
        return _error_page("Откройте приложение из группы ВКонтакте.")

    group = await get_group(group_id)
    if not group:
        return _error_page("Группа не найдена")

    from database.service import get_user_stats

    stats = await get_user_stats(group_id, vk_user_id)

    # Calculate level progress
    xp_for_current = (stats.level - 1) ** 2 * 10 if stats.level > 1 else 0
    xp_for_next = stats.level ** 2 * 10
    xp_in_level = stats.xp - xp_for_current
    xp_needed = xp_for_next - xp_for_current
    progress_pct = min(100, int(xp_in_level / xp_needed * 100)) if xp_needed > 0 else 0

    # Find user's rank
    from database.service import profile_details

    rank, requests_left = await profile_details(stats)

    # VIP status
    vip_html = ""
    if stats.is_vip:
        expires = stats.vip_expires.strftime("%d.%m.%Y") if stats.vip_expires else "Навсегда"
        vip_html = f'<div style="background:#7c4dff;color:white;padding:8px 14px;border-radius:8px;font-size:0.85rem;margin-bottom:10px;">⭐ VIP до {expires}</div>'

    # Achievements
    badges = []
    if stats.messages_count >= 1:
        badges.append(("💬", "Первое слово"))
    if stats.messages_count >= 50:
        badges.append(("🗣", "Болтун"))
    if stats.messages_count >= 200:
        badges.append(("📢", "Оратор"))
    if stats.level >= 5:
        badges.append(("⭐", "Уровень 5"))
    if stats.level >= 10:
        badges.append(("🌟", "Уровень 10"))
    if stats.level >= 25:
        badges.append(("💎", "Уровень 25"))
    if stats.reputation >= 10:
        badges.append(("👍", "Уважаемый"))
    if stats.reputation >= 50:
        badges.append(("🏅", "Авторитет"))
    if stats.xp >= 1000:
        badges.append(("🔥", "1000 XP"))
    if stats.xp >= 5000:
        badges.append(("🚀", "5000 XP"))
    if stats.is_vip:
        badges.append(("👑", "VIP"))
    if rank != "—" and rank <= 3:
        badges.append(("🏆", f"Топ-{rank}"))

    badges_html = ""
    if badges:
        items = "".join(f'<div style="display:inline-flex;align-items:center;gap:3px;background:#f5f5f5;padding:4px 10px;border-radius:12px;font-size:0.78rem;"><span style="font-size:1rem;">{icon}</span>{label}</div>' for icon, label in badges)
        badges_html = f'<div class="card"><div class="card-title" style="font-size:0.9rem;">🎖 Достижения ({len(badges)})</div><div style="display:flex;flex-wrap:wrap;gap:6px;">{items}</div></div>'

    is_admin = group.admin_vk_id == vk_user_id
    nav = _bottom_nav("profile", group_id, is_admin)
    group_name = escape(group.group_name or f"Группа {group_id}")

    content = f"""
    {vip_html}
    <div class="card">
        <div style="text-align:center;padding:8px 0;">
            <div style="font-size:2.5rem;line-height:1;">👤</div>
            <div style="font-size:0.8rem;color:#888;margin-top:4px;">{group_name}</div>
            <div style="font-size:1.4rem;font-weight:700;margin-top:4px;">Уровень {stats.level}</div>
            <div style="font-size:0.82rem;color:#888;margin-top:2px;">Ранг #{rank}</div>
        </div>
        <div style="margin:12px 0 4px;">
            <div style="display:flex;justify-content:space-between;font-size:0.75rem;color:#888;">
                <span>{stats.xp} XP</span>
                <span>{xp_for_next} XP</span>
            </div>
            <div class="progress-bar">
                <div class="progress-fill" style="width:{progress_pct}%"></div>
            </div>
            <div style="text-align:center;font-size:0.72rem;color:#aaa;margin-top:3px;">
                Ещё {xp_for_next - stats.xp} XP до уровня {stats.level + 1}
            </div>
        </div>
    </div>

    <div class="stat-grid">
        <div class="stat-item">
            <div class="stat-value">{stats.messages_count}</div>
            <div class="stat-label">Комментариев с XP</div>
        </div>
        <div class="stat-item">
            <div class="stat-value">{stats.reputation}</div>
            <div class="stat-label">Репутация</div>
        </div>
        <div class="stat-item">
            <div class="stat-value">{stats.balance:.0f}</div>
            <div class="stat-label">Коинов</div>
        </div>
        <div class="stat-item">
            <div class="stat-value">{requests_left}</div>
            <div class="stat-label">Осталось запросов</div>
        </div>
    </div>

    {badges_html}

    <div class="card">
        <div class="card-title" style="font-size:0.9rem;">📊 Как получить XP</div>
        <div style="font-size:0.82rem;color:#666;line-height:1.8;">
            💬 Комментарии на стене — 1-5 XP<br>
            👍 Лайки постов — {escape(await get_setting(group_id, "xp_per_like", "2"))} XP<br>
            🔁 Репосты — {escape(await get_setting(group_id, "xp_per_repost", "5"))} XP<br>
            Предупреждений: {stats.warnings}/3
        </div>
    </div>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Профиль", content, body_class="has-nav"))


@router.get("/miniapp/leaderboard")
async def miniapp_leaderboard(request: Request):
    """Leaderboard page — top users with filtering."""
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла.")

    vk_user_id = auth["uid"]
    # Группа из подписанного токена важнее ?gid= (иначе чужие лидерборды/профили).
    group_id = int(auth.get("gid") or request.query_params.get("gid", 0))
    sort_by = request.query_params.get("sort", "xp")

    if not group_id:
        return _error_page("Откройте приложение из группы.")

    group = await get_group(group_id)
    if not group:
        return _error_page("Группа не найдена")

    from database.service import get_top_users

    if sort_by not in ("xp", "level", "messages", "rep"):
        sort_by = "xp"

    top = await get_top_users(group_id, order_by=sort_by, limit=50)

    # Resolve names via VK API
    names = {}
    if top:
        try:
            from core.crypto import decrypt_token
            from vkbottle import API
            vk_token = decrypt_token(group.access_token)
            api = API(token=vk_token)
            vk_ids = [u.vk_id for u in top]
            users = await api.users.get(user_ids=vk_ids)
            names = {u.id: f"{u.first_name} {u.last_name}" for u in users}
        except Exception:
            pass

    # Filter tabs
    sort_labels = {"xp": "По XP", "level": "По уровню", "messages": "Сообщения", "rep": "Репутация"}
    tabs_html = ""
    for key, label in sort_labels.items():
        cls = "filter-tab active" if key == sort_by else "filter-tab"
        tabs_html += f'<a href="/miniapp/leaderboard?gid={group_id}&sort={key}" class="{cls}">{label}</a>'

    # Rows
    rows_html = ""
    if not top:
        rows_html = '<p style="text-align:center;color:#aaa;padding:24px;">Пока нет участников. Напишите боту в группе, чтобы начать!</p>'
    else:
        for i, u in enumerate(top, 1):
            name = escape(names.get(u.vk_id, f"id{u.vk_id}"))
            rank_cls = {1: "gold", 2: "silver", 3: "bronze"}.get(i, "")
            me_cls = "lb-me" if u.vk_id == vk_user_id else ""
            stat_val = {"xp": u.xp, "level": u.level, "messages": u.messages_count, "rep": u.reputation}.get(sort_by, u.xp)
            stat_label = {"xp": "XP", "level": "ур.", "messages": "сообщ.", "rep": "реп."}.get(sort_by, "XP")
            rows_html += f"""
            <div class="lb-row {me_cls}">
                <div class="lb-rank {rank_cls}">{i}</div>
                <div class="lb-info">
                    <div class="lb-name">{name}</div>
                    <div class="lb-stats">Ур. {u.level} · {u.messages_count} сообщ.</div>
                </div>
                <div class="lb-xp">{stat_val} {stat_label}</div>
            </div>
            """

    is_admin = group.admin_vk_id == vk_user_id
    nav = _bottom_nav("leaderboard", group_id, is_admin)

    content = f"""
    <div class="card" style="padding-bottom:4px;">
        <div class="card-title">🏆 Рейтинг участников</div>
        <div class="filter-tabs">{tabs_html}</div>
    </div>
    <div class="card" style="padding:0;">
        {rows_html}
    </div>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Рейтинг", content, body_class="has-nav"))


@router.get("/miniapp/shop")
async def miniapp_shop(request: Request):
    """Shop page — VIP and coins."""
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла.")

    vk_user_id = auth["uid"]
    # Группа из подписанного токена важнее ?gid= (иначе чужие лидерборды/профили).
    group_id = int(auth.get("gid") or request.query_params.get("gid", 0))

    if not group_id:
        return _error_page("Откройте приложение из группы.")

    group = await get_group(group_id)
    if not group:
        return _error_page("Группа не найдена")

    from database.service import get_user_stats
    stats = await get_user_stats(group_id, vk_user_id)

    balance_html = f"""
    <div class="card" style="text-align:center;">
        <div style="font-size:0.82rem;color:#888;">Ваш баланс</div>
        <div style="font-size:1.8rem;font-weight:700;color:#222;">{stats.balance:.0f} <span style="font-size:0.9rem;color:#888;">коинов</span></div>
    </div>
    """

    vip_status = ""
    if stats.is_vip:
        expires = stats.vip_expires.strftime("%d.%m.%Y") if stats.vip_expires else "Навсегда"
        vip_status = f'<div style="background:#e8f5e9;color:#2e7d32;padding:10px 14px;border-radius:8px;font-size:0.85rem;margin-bottom:10px;">✓ У вас VIP до {expires}</div>'

    nav = _bottom_nav("shop", group_id, group.admin_vk_id == vk_user_id)
    content = f'{balance_html}{vip_status}<div class="card">Покупки временно недоступны.</div>{nav}'
    return HTMLResponse(_miniapp_html("Магазин", content, body_class="has-nav"))


# ─── Admin pages ─────────────────────────────────────────────────────────────

def _admin_check(auth: dict | None, group) -> str | None:
    """Return error HTML or None if admin access is OK."""
    if not auth:
        return "Сессия истекла"
    if not group:
        return "Группа не найдена"
    if group.admin_vk_id != auth["uid"]:
        return "Нет доступа"
    return None


@router.get("/miniapp/admin/analytics")
async def miniapp_analytics(request: Request):
    """Analytics dashboard for admins."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", auth.get("gid", 0) if auth else 0))

    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return _error_page(err)

    from database.service import get_post_analytics, get_top_users, get_pending_suggestions

    posts = await get_post_analytics(group_id, limit=20)
    top = await get_top_users(group_id, order_by="xp", limit=5)
    pending = await get_pending_suggestions(group_id, limit=100)

    # Summary stats
    total_likes = sum(p.likes for p in posts)
    total_views = sum(p.views for p in posts)
    total_reposts = sum(p.reposts for p in posts)
    total_comments = sum(p.comments for p in posts)
    avg_likes = total_likes // len(posts) if posts else 0
    avg_views = total_views // len(posts) if posts else 0

    # Post rows
    posts_html = ""
    if posts:
        for p in posts:
            date = p.published_at.strftime("%d.%m %H:%M") if p.published_at else "—"
            posts_html += f"""
            <div class="lb-row">
                <div style="flex:1;">
                    <div style="font-size:0.85rem;font-weight:600;">Пост #{p.vk_post_id}</div>
                    <div style="font-size:0.72rem;color:#888;">{date}</div>
                </div>
                <div style="display:flex;gap:10px;font-size:0.8rem;color:#555;">
                    <span>👍 {p.likes}</span>
                    <span>🔁 {p.reposts}</span>
                    <span>💬 {p.comments}</span>
                    <span>👁 {p.views}</span>
                </div>
            </div>
            """
    else:
        posts_html = '<p style="text-align:center;color:#aaa;padding:20px;">Нет данных. Статистика обновляется раз в час.</p>'

    # Top users mini
    top_html = ""
    for i, u in enumerate(top, 1):
        top_html += f'<div style="display:flex;justify-content:space-between;padding:4px 0;font-size:0.85rem;"><span>{i}. id{u.vk_id}</span><span style="color:#2688EB;font-weight:600;">{u.xp} XP</span></div>'

    nav = _bottom_nav("settings", group_id, True)

    content = f"""
    <a href="/miniapp/group/{group_id}" class="back">← Настройки</a>
    <div class="card" style="background:linear-gradient(135deg,#1976d2,#0d47a1);color:white;">
        <div class="card-title" style="color:white;">📊 Аналитика</div>
        <p style="opacity:0.85;font-size:0.8rem;">Последние {len(posts)} постов</p>
    </div>

    <div class="stat-grid">
        <div class="stat-item">
            <div class="stat-value">{total_likes}</div>
            <div class="stat-label">Лайков</div>
        </div>
        <div class="stat-item">
            <div class="stat-value">{total_views}</div>
            <div class="stat-label">Просмотров</div>
        </div>
        <div class="stat-item">
            <div class="stat-value">{total_reposts}</div>
            <div class="stat-label">Репостов</div>
        </div>
        <div class="stat-item">
            <div class="stat-value">{total_comments}</div>
            <div class="stat-label">Комментариев</div>
        </div>
    </div>

    <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
            <div class="card-title" style="margin:0;">Среднее на пост</div>
        </div>
        <div style="display:flex;gap:16px;font-size:0.9rem;">
            <span>👍 {avg_likes}</span>
            <span>👁 {avg_views}</span>
        </div>
    </div>

    <div class="card">
        <div class="card-title">📈 Посты</div>
        <div style="margin:0 -12px;">{posts_html}</div>
    </div>

    <div class="card">
        <div class="card-title">🏆 Топ-5 участников</div>
        {top_html if top_html else '<p style="color:#aaa;font-size:0.85rem;">Нет данных</p>'}
    </div>

    <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
            <span style="font-size:0.9rem;">📝 Предложений на модерации</span>
            <span style="font-size:1.2rem;font-weight:700;">{len(pending)}</span>
        </div>
        {'<a href="/miniapp/admin/suggestions?gid=' + str(group_id) + '" class="btn btn-sm" style="margin-top:8px;display:block;text-align:center;">Открыть предложку</a>' if pending else ""}
    </div>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Аналитика", content, body_class="has-nav"))


@router.get("/miniapp/admin/create-post")
async def miniapp_create_post_page(request: Request):
    """Create post page — AI generation or manual text."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", auth.get("gid", 0) if auth else 0))

    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return _error_page(err)

    nav = _bottom_nav("settings", group_id, True)

    content = f"""
    <a href="/miniapp/group/{group_id}" class="back">← Настройки</a>
    <div class="card">
        <div class="card-title">✏️ Создать пост</div>

        <div style="margin-bottom:16px;">
            <div class="filter-tabs">
                <button class="filter-tab active" onclick="showPostMode('ai')">🤖 AI-генерация</button>
                <button class="filter-tab" onclick="showPostMode('manual')">📝 Вручную</button>
                <button class="filter-tab" onclick="showPostMode('url')">🔗 Из URL</button>
            </div>
        </div>

        <div id="mode-ai" class="tab-content active">
            <label style="font-size:0.85rem;font-weight:500;">Тема поста</label>
            <input type="text" id="ai-topic" placeholder="Оставьте пустым для случайной темы" style="margin-bottom:10px;">
            <button class="btn" onclick="generatePost()" id="btn-generate" style="width:100%;">Сгенерировать</button>
        </div>

        <div id="mode-manual" class="tab-content">
            <label style="font-size:0.85rem;font-weight:500;">Текст поста</label>
            <textarea id="manual-text" maxlength="4000" oninput="showPreview(this.value)" rows="6" placeholder="Напишите текст поста..."></textarea>
        </div>

        <div id="mode-url" class="tab-content">
            <label style="font-size:0.85rem;font-weight:500;">URL источника</label>
            <input type="text" id="url-source" placeholder="https://..." style="margin-bottom:8px;">
            <label style="font-size:0.85rem;font-weight:500;">Инструкция (необязательно)</label>
            <input type="text" id="url-instruction" placeholder="Напиши краткий пересказ..." style="margin-bottom:10px;">
            <button class="btn" onclick="generateFromUrl()" id="btn-from-url" style="width:100%;">Написать статью</button>
        </div>
    </div>

    <div id="preview-card" class="card" style="display:none;">
        <div class="card-title">👁 Превью</div>
        <div id="preview-text" style="font-size:0.88rem;line-height:1.6;white-space:pre-wrap;max-height:300px;overflow-y:auto;"></div>
        <div style="display:flex;gap:8px;margin-top:12px;">
            <button class="btn" onclick="publishPost()" id="btn-publish" style="flex:1;">Опубликовать</button>
            <button class="btn" onclick="schedulePost()" style="flex:1;background:#7b1fa2;">Запланировать</button>
        </div>
        <div id="schedule-row" style="display:none;margin-top:8px;">
            <input type="datetime-local" id="schedule-time" style="width:100%;">
            <button class="btn btn-sm" onclick="confirmSchedule()" style="margin-top:6px;width:100%;">Подтвердить</button>
        </div>
    </div>

    <div id="post-status" style="text-align:center;padding:8px;font-size:0.85rem;color:#888;"></div>

    <script>
    var currentText = '';
    var currentMode = 'ai';

    function showPostMode(mode) {{
        currentMode = mode;
        showPreview(mode === 'manual' ? document.getElementById('manual-text').value : '');
        document.getElementById('schedule-row').style.display = 'none';
        document.querySelectorAll('#mode-ai,#mode-manual,#mode-url').forEach(function(el){{ el.classList.remove('active'); }});
        document.getElementById('mode-' + mode).classList.add('active');
        document.querySelectorAll('.filter-tab').forEach(function(el){{ el.classList.remove('active'); }});
        event.target.classList.add('active');
    }}

    function setStatus(msg) {{ document.getElementById('post-status').textContent = msg; }}
    function showPreview(text) {{
        currentText = text;
        document.getElementById('preview-text').textContent = text;
        document.getElementById('preview-card').style.display = text.trim() ? 'block' : 'none';
        if(text && currentMode !== 'manual') document.getElementById('preview-card').scrollIntoView({{behavior:'smooth'}});
    }}

    const commands = new Map();
    function command(key) {{
        if (!commands.has(key)) commands.set(key,crypto.randomUUID());
        return commands.get(key);
    }}
    function generatePost() {{
        var topic = document.getElementById('ai-topic').value;
        var btn = document.getElementById('btn-generate');
        btn.disabled = true; btn.textContent = 'Генерация...';
        setStatus('ИИ пишет пост...');
        fetch('/miniapp/admin/api/generate?gid={group_id}', {{method:'POST',body:JSON.stringify({{topic}})}})
            .then(function(r){{ return r.json(); }})
            .then(function(data) {{
                btn.disabled = false; btn.textContent = 'Сгенерировать';
                if (data.text) {{ if(currentMode==='ai') showPreview(data.text); setStatus(''); }}
                else {{ setStatus('Ошибка: ' + (data.error || 'не удалось')); }}
            }}).catch(function(){{ btn.disabled=false; btn.textContent='Сгенерировать'; setStatus('Ошибка сети'); }});
    }}

    function generateFromUrl() {{
        var url = document.getElementById('url-source').value;
        var instr = document.getElementById('url-instruction').value;
        if (!url) {{ setStatus('Введите URL'); return; }}
        var btn = document.getElementById('btn-from-url');
        btn.disabled = true; btn.textContent = 'Генерация...';
        setStatus('ИИ пишет статью...');
        fetch('/miniapp/admin/api/generate-from-url?gid={group_id}', {{method:'POST',body:JSON.stringify({{url,instruction:instr}})}})
            .then(function(r){{ return r.json(); }})
            .then(function(data) {{
                btn.disabled = false; btn.textContent = 'Написать статью';
                if (data.text) {{ if(currentMode==='url') showPreview(data.text); setStatus(''); }}
                else {{ setStatus('Ошибка: ' + (data.error || 'не удалось')); }}
            }}).catch(function(){{ btn.disabled=false; btn.textContent='Написать статью'; setStatus('Ошибка сети'); }});
    }}

    function publishPost() {{
        var text = currentMode === 'manual' ? document.getElementById('manual-text').value : currentText;
        if (!text) {{ setStatus('Нет текста'); return; }}
        var btn = document.getElementById('btn-publish');
        btn.disabled = true; btn.textContent = 'Публикация...';
        fetch('/miniapp/admin/api/publish?gid={group_id}', {{
            method:'POST', headers:{{'Content-Type':'application/json'}},
            body: JSON.stringify({{text,request_id:command('post'+text)}})
        }}).then(function(r){{ return r.json(); }})
        .then(function(data) {{
            btn.disabled=false; btn.textContent='Опубликовать';
            if (data.ok) {{ showToast('Опубликовано!'); setStatus('Пост #' + data.vk_post_id + ' на стене'); }}
            else {{ setStatus('Ошибка: ' + (data.error||'?')); }}
        }}).catch(function(){{ btn.disabled=false; btn.textContent='Опубликовать'; setStatus('Ошибка сети'); }});
    }}

    function schedulePost() {{
        document.getElementById('schedule-row').style.display = 'block';
    }}

    function confirmSchedule() {{
        var text = currentMode === 'manual' ? document.getElementById('manual-text').value : currentText;
        var dt = document.getElementById('schedule-time').value;
        if (!text || !dt) {{ setStatus('Введите текст и время'); return; }}
        fetch('/miniapp/admin/api/schedule?gid={group_id}', {{
            method:'POST', headers:{{'Content-Type':'application/json'}},
            body: JSON.stringify({{text, scheduled_at: new Date(dt).toISOString(), request_id:command('plan'+dt+text)}})
        }}).then(function(r){{ return r.json(); }})
        .then(function(data) {{
            if (data.ok) {{ showToast('Запланировано!'); setStatus('Пост запланирован на ' + dt); }}
            else {{ setStatus('Ошибка: ' + (data.error||'?')); }}
        }}).catch(function(){{ setStatus('Ошибка сети'); }});
    }}
    </script>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Создать пост", content, body_class="has-nav"))


@router.get("/miniapp/admin/suggestions")
async def miniapp_suggestions(request: Request):
    """Suggestions review page."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", auth.get("gid", 0) if auth else 0))

    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return _error_page(err)

    from database.service import get_pending_suggestions

    pending = await get_pending_suggestions(group_id, limit=50)
    nav = _bottom_nav("settings", group_id, True)

    items_html = ""
    if not pending:
        items_html = '<p style="text-align:center;color:#aaa;padding:24px;">Нет предложений на модерации</p>'
    else:
        for s in pending:
            date = s.created_at.strftime("%d.%m %H:%M") if s.created_at else ""
            from handlers.suggestions import preview
            text_preview=escape(preview(s))
            items_html += f"""
            <div class="card" id="suggestion-{s.id}">
                <div style="display:flex;justify-content:space-between;margin-bottom:6px;">
                    <span style="font-size:0.8rem;color:#888;">от id{s.from_vk_id} · {date}</span>
                    <span style="font-size:0.8rem;color:#2688EB;">#{s.id}</span>
                </div>
                <div style="font-size:0.88rem;line-height:1.5;margin-bottom:10px;white-space:pre-wrap;overflow-wrap:anywhere;">{text_preview}</div>
                <div style="display:flex;gap:8px;">
                    <button class="btn btn-sm" style="flex:1;" onclick="reviewSuggestion({s.id},'approve')">✓ Принять</button>
                    <button class="btn btn-sm btn-danger" style="flex:1;" onclick="reviewSuggestion({s.id},'reject')">✕ Отклонить</button>
                </div>
            </div>
            """

    content = f"""
    <a href="/miniapp/group/{group_id}" class="back">← Настройки</a>
    <div class="card" style="background:linear-gradient(135deg,#ff9800,#f57c00);color:white;">
        <div class="card-title" style="color:white;">📝 Предложка</div>
        <p style="opacity:0.85;font-size:0.8rem;">{len(pending)} на модерации</p>
    </div>
    {items_html}

    <script>
    function reviewSuggestion(id, action) {{
        fetch('/miniapp/admin/api/review-suggestion?gid={group_id}', {{
            method:'POST', headers:{{'Content-Type':'application/json'}},
            body: JSON.stringify({{suggestion_id: id, action: action}})
        }}).then(function(r){{ return r.json(); }})
        .then(function(data) {{
            if (data.ok) {{
                showToast(action === 'approve' ? 'Опубликовано!' : 'Отклонено');
                document.getElementById('suggestion-'+id).style.display='none';
            }} else {{ showToast('Ошибка: ' + (data.error||'?')); }}
        }}).catch(function(){{ showToast('Ошибка сети'); }});
    }}
    </script>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Предложка", content, body_class="has-nav"))


# ─── Admin API endpoints ──────────────────────────────────────────────────────

@router.post("/miniapp/admin/api/generate")
async def api_generate_post(request: Request):
    """Generate a post via AI."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return JSONResponse({"error": err}, status_code=403)

    topic = (await request.json()).get("topic", "")
    from core.ai_brain import generate_post
    try:
        text = await generate_post(group_id=group_id, topic=topic)
        if not is_publishable(text):
            return JSONResponse({"error": "Не удалось подготовить текст"}, 422)
        return JSONResponse({"text": text})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/miniapp/admin/api/generate-from-url")
async def api_generate_from_url(request: Request):
    """Generate article from URL."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return JSONResponse({"error": err}, status_code=403)

    data = await request.json()
    url, instruction = data.get("url", ""), data.get("instruction", "")
    if not url:
        return JSONResponse({"error": "URL не указан"}, status_code=400)

    from core.content_writer import write_from_url
    try:
        text = await write_from_url(group_id=group_id, url=url, instruction=instruction)
        if not is_publishable(text):
            return JSONResponse({"error": "Не удалось подготовить текст"}, 422)
        return JSONResponse({"text": text})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/miniapp/admin/api/publish")
async def api_publish_post(request: Request):
    """Publish post to VK wall."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return JSONResponse({"error": err}, status_code=403)

    data = await request.json()
    text = data.get("text", "").strip()
    if is_delivery_error(text) or len(text) > 4000:
        return JSONResponse({"error": "Проверьте текст"}, 400)
    from core.crypto import decrypt_token
    from core.telegram import send_to_telegram
    from vkbottle import API

    key = digest(["post", group_id, auth["uid"], data.get("request_id") or text])
    try:
        old = await reserve(key, group_id, {"text": text})
        if old:
            return JSONResponse(old)
        api = API(token=decrypt_token(group.access_token))
        result = await api.wall.post(owner_id=-group_id, message=text, guid=key[:32])
        if not result or not result.post_id:
            raise RuntimeError
        receipt = await finish(key, {"ok": True, "vk_post_id": result.post_id})
    except Exception:
        return JSONResponse({"error": "Публикация не подтверждена. Сверьте со стеной перед повтором."}, 409)
    try:
        await send_to_telegram(group_id, text, result.post_id)
    except Exception:
        logger.warning("Telegram cross-post failed for group %s", group_id)
    return JSONResponse(receipt)


@router.post("/miniapp/admin/api/schedule")
async def api_schedule_post(request: Request):
    from database.service import schedule_once

    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    if err := _admin_check(auth, await get_group(group_id)):
        return JSONResponse({"error": err}, 403)
    data = await request.json()
    text = data.get("text", "").strip()
    if is_delivery_error(text) or len(text) > 4000:
        return JSONResponse({"error": "Проверьте текст"}, 400)
    try:
        when = parse_future(data.get("scheduled_at"))
        payload = dict(text=text, at=when.isoformat())
        key = digest(["plan", group_id, auth["uid"], data.get("request_id") or payload])
        old = await reserve(key, group_id, payload)
        return JSONResponse(old or await schedule_once(group_id, text, when, key))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)


@router.post("/miniapp/admin/api/plan/{post_id}")
async def edit_plan(request: Request, post_id: int, gid: int):
    from database.engine import async_session
    from database.models import ScheduledPost
    from sqlalchemy import update

    if err := _admin_check(_get_auth(request), await get_group(gid)):
        return JSONResponse({"error": err}, 403)
    data = await request.json()
    try:
        values = {}
        if data.get("cancel") is True:
            values.update(status="cancelled", content_hash=None)
        else:
            if "at" in data:
                values["scheduled_at"] = parse_future(data["at"])
            if "text" in data:
                text = data["text"]
                if not isinstance(text, str) or is_delivery_error(text) or len(text) > 4000:
                    raise ValueError("Проверьте текст поста")
                values["text"] = text
            if not values:
                raise ValueError("Укажите текст или время")
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    async with async_session.begin() as s:
        changed = await s.execute(
            update(ScheduledPost)
            .where(
                ScheduledPost.id == post_id, ScheduledPost.group_id == gid, ScheduledPost.status == "pending"
            )
            .values(**values)
        )
        if not changed.rowcount:
            return JSONResponse({"error": "Пост уже недоступен для изменения"}, 409)
    return JSONResponse({"ok": True})


@router.post("/miniapp/admin/api/review-suggestion")
async def api_review_suggestion(request: Request):
    """Approve or reject a suggestion."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return JSONResponse({"error": err}, status_code=403)

    data = await request.json()
    suggestion_id = data.get("suggestion_id", 0)
    action = data.get("action", "")

    from handlers.suggestions import review
    from web.vk_callback import _build_context

    result = await review(await _build_context(group_id), suggestion_id, action)
    return JSONResponse(result, 200 if result.get("ok") else 409)


@router.get("/miniapp/admin/calendar")
async def miniapp_calendar(request: Request):
    """Content calendar — scheduled posts view."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", auth.get("gid", 0) if auth else 0))

    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return _error_page(err)

    from datetime import datetime, timezone, timedelta
    from database.service import get_content_plan

    # Calendar boundaries are UTC. Each time also shows the local date and hour.
    try:
        week = int(request.query_params.get("week", "0"))
        if abs(week) > 5200:
            raise ValueError
    except ValueError:
        return _error_page("Проверьте номер недели")
    now = datetime.now(timezone.utc) + timedelta(weeks=week)
    days_html = ""

    for day_offset in range(7):
        day = now + timedelta(days=day_offset)
        posts = await get_content_plan(group_id, day)

        day_label = (
            "Сегодня" if day_offset == 0 else ("Завтра" if day_offset == 1 else day.strftime("%d.%m %a"))
        )
        if week:
            day_label = day.strftime("%d.%m.%Y")
        posts_count = len(posts)

        posts_items = ""
        if posts:
            for p in posts:
                time_str = f'<time datetime="{p.scheduled_at.isoformat()}Z">{p.scheduled_at:%H:%M} UTC</time>'
                status_cls = {
                    "pending": "🕐",
                    "published": "✅",
                    "failed": "❌",
                    "cancelled": "Отменён",
                    "uncertain": "Сверить с VK",
                    "publishing": "Отправка",
                }.get(p.status, "")
                source_label = {
                    "manual": "вручную",
                    "ai": "ИИ",
                    "parsed": "парсинг",
                    "suggested": "предложка",
                }.get(p.source.split(":")[0] if p.source else "", p.source or "")
                source_label = escape(source_label)  # task:<имя из URL> — пользовательские данные
                text_preview = escape(p.text[:80]) + ("..." if len(p.text) > 80 else "")
                controls = (
                    f"""<details><summary>Изменить пост</summary>
                    <textarea id="plan{p.id}" maxlength="4000">{escape(p.text)}</textarea>
                    <button class="btn btn-sm" onclick="editPlan({p.id},false,true)">Сохранить текст</button>
                    <input id="dt{p.id}" type="datetime-local">
                    <button class="btn btn-sm" onclick="editPlan({p.id},false)">Перенести</button>
                    <button class="btn btn-sm" onclick="editPlan({p.id},true)">Отменить</button></details>"""
                    if p.status == "pending"
                    else ""
                )
                posts_items += f"""
                <div style="padding:8px 0;border-bottom:1px solid #f0f0f0;">
                    <div style="display:flex;justify-content:space-between;align-items:center;">
                        <span style="font-weight:600;font-size:0.85rem;">{status_cls} {time_str}</span>
                        <span style="font-size:0.72rem;color:#888;background:#f5f5f5;padding:2px 6px;border-radius:4px;">{source_label}</span>
                    </div>
                    <div style="font-size:0.8rem;color:#555;margin-top:3px;">{text_preview}</div>{controls}
                </div>
                """
        else:
            posts_items = (
                '<div style="padding:12px;text-align:center;color:#bbb;font-size:0.82rem;">Нет постов</div>'
            )

        dot_color = "#4caf50" if posts_count > 0 else "#e0e0e0"
        days_html += f"""
        <div class="card" style="padding:12px 16px;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
                <div style="font-weight:600;font-size:0.9rem;">
                    <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:{dot_color};margin-right:6px;"></span>
                    {day_label}
                </div>
                <span style="font-size:0.75rem;color:#888;">{posts_count} пост(ов)</span>
            </div>
            {posts_items}
        </div>
        """

    nav = _bottom_nav("settings", group_id, True)

    content = f"""
    <a href="/miniapp/group/{group_id}" class="back">← Настройки</a>
    <div class="card" style="background:linear-gradient(135deg,#7b1fa2,#4a148c);color:white;">
        <div class="card-title" style="color:white;">📅 Контент-план</div>
        <p style="opacity:0.85;font-size:0.8rem;">7 дней по UTC. При переносе укажите местное время.</p>
    </div>
    <a href="/miniapp/admin/create-post?gid={group_id}" class="btn" style="display:block;text-align:center;margin-bottom:10px;">+ Создать пост</a>
    <div class="card">
        <a href="?gid={group_id}&week={week - 1}">← Неделя</a> ·
        <a href="?gid={group_id}">Сегодня</a> ·
        <a href="?gid={group_id}&week={week + 1}">Неделя →</a>
    </div>
    {days_html}
    <script>
    for (const t of document.querySelectorAll('time')) {{
        t.textContent += ' · ' + new Date(t.dateTime).toLocaleString();
    }}
    async function editPlan(id,cancel,editText=false) {{
        const dt = document.getElementById('dt'+id).value;
        if(!cancel && !editText && !dt) return showToast('Укажите местное время');
        if(cancel && !confirm('Отменить публикацию?')) return;
        const r = await fetch('/miniapp/admin/api/plan/'+id+'?gid={group_id}',{{
          method:'POST',body:JSON.stringify(editText?{{text:document.getElementById('plan'+id).value}}:cancel?{{cancel}}:{{at:new Date(dt).toISOString()}})}});
        if(r.ok) location.reload(); else showToast((await r.json()).error);
    }}
    </script>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Контент-план", content, body_class="has-nav"))


# ─── Newsletter ───────────────────────────────────────────────────────────────

@router.get("/miniapp/admin/newsletter")
async def miniapp_newsletter_page(request: Request):
    from database.engine import async_session
    from database.models import Newsletter
    from sqlalchemy import select

    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    if err := _admin_check(auth, await get_group(group_id)):
        return _error_page(err)
    nav = _bottom_nav("settings", group_id, True)
    async with async_session() as s:
        nl = await s.scalar(
            select(Newsletter).where(Newsletter.group_id == group_id).order_by(Newsletter.id.desc())
        )
    labels = {"sending": "Отправляется", "failed": "Сбой", "sent": "Завершена", "partial": "Частично"}
    progress = ""
    if nl:
        status = (
            nl.status
            if nl.status != "sent" or nl.sent_count == nl.total_recipients
            else "partial"
            if nl.sent_count
            else "failed"
        )
        progress = f'<div class="card">#{nl.id} · {labels.get(status, "Проверьте")} · Доставлено {nl.sent_count} из {nl.total_recipients}</div>'
    content = f"""
    <a href="/miniapp/group/{group_id}" class="back">← Настройки</a>
    {progress}
    <div class="card" style="background:linear-gradient(135deg,#d32f2f,#b71c1c);color:white;">
        <div class="card-title" style="color:white;">📨 Рассылка</div>
        <p style="opacity:0.85;font-size:0.8rem;">Отправка сообщения всем участникам группы</p>
    </div>

    <div class="card">
        <label style="font-size:0.85rem;font-weight:600;display:block;margin-bottom:6px;">Текст рассылки</label>
        <textarea id="nl-text" rows="5" placeholder="Привет! У нас для вас отличные новости..."></textarea>

        <div style="margin-top:12px;">
            <label style="font-size:0.82rem;color:#888;">
                <input type="checkbox" id="nl-confirm" style="margin-right:6px;">
                Я понимаю, что сообщение будет отправлено всем участникам группы
            </label>
        </div>

        <button class="btn" id="nl-btn" onclick="sendNewsletter()" style="width:100%;margin-top:12px;" disabled>Отправить рассылку</button>
        <div id="nl-status" style="text-align:center;font-size:0.82rem;color:#888;margin-top:8px;"></div>
    </div>

    <div class="card">
        <div style="font-size:0.82rem;color:#888;">
            ⚠️ Рассылка отправляется в ЛС каждому участнику.<br>
            Это может занять время для больших групп.<br>
            VK может ограничить отправку если участников много.
        </div>
    </div>

    <script>
    document.getElementById('nl-confirm').addEventListener('change', function() {{
        document.getElementById('nl-btn').disabled = !this.checked;
    }});

    function sendNewsletter() {{
        var text = document.getElementById('nl-text').value.trim();
        if (!text) {{ document.getElementById('nl-status').textContent = 'Введите текст'; return; }}

        var btn = document.getElementById('nl-btn');
        btn.disabled = true; btn.textContent = 'Отправка...';
        document.getElementById('nl-status').textContent = 'Запуск рассылки...';

        fetch('/miniapp/admin/api/newsletter?gid={group_id}', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: JSON.stringify({{text: text}})
        }}).then(function(r) {{ return r.json(); }})
        .then(function(data) {{
            btn.textContent = 'Отправить рассылку';
            document.getElementById('nl-confirm').checked = false;
            btn.disabled = true;
            if (data.ok) {{
                document.getElementById('nl-status').innerHTML = '<span style="color:#2e7d32;">✓ Рассылка запущена! ' + data.total + ' получателей</span>';
                showToast('Рассылка запущена!');
            }} else {{
                document.getElementById('nl-status').textContent = 'Ошибка: ' + (data.error || '?');
            }}
        }}).catch(function() {{
            btn.disabled = false; btn.textContent = 'Отправить рассылку';
            document.getElementById('nl-status').textContent = 'Ошибка сети';
        }});
    }}
    </script>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Рассылка", content, body_class="has-nav"))


@router.post("/miniapp/admin/api/newsletter")
async def api_send_newsletter(request: Request):
    """Start a newsletter broadcast."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", 0))
    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return JSONResponse({"error": err}, status_code=403)

    data = await request.json()
    text = data.get("text", "").strip()
    if len(text) < 10:
        return JSONResponse({"error": "Текст рассылки слишком короткий (мин. 10 символов)."}, status_code=400)

    from tasks.newsletter import enqueue
    from web.vk_callback import _build_context

    try:
        return JSONResponse(await enqueue(await _build_context(group_id), text))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)
    except Exception:
        return JSONResponse({"error": "Не удалось подготовить рассылку"}, 503)


@router.get("/miniapp/onboarding")
async def miniapp_onboarding(request: Request):
    """Onboarding checklist for new groups."""
    auth = _get_auth(request)
    group_id = int(request.query_params.get("gid", auth.get("gid", 0) if auth else 0))

    group = await get_group(group_id) if group_id else None
    err = _admin_check(auth, group)
    if err:
        return _error_page(err)

    # Check what's configured
    ai_desc = await get_setting(group_id, "group_description") or await get_setting(
        group_id, "ai_group_description"
    )
    sources = await get_content_sources(group_id)
    autopost = (await get_setting(group_id, "autopost_enabled", "false")).lower() == "true"
    widget = (await get_setting(group_id, "widget_enabled", "false")).lower() == "true"
    telegram = (await get_setting(group_id, "telegram_enabled", "false")).lower() == "true"

    steps = [
        (
            "ai",
            "🤖 Настроить ИИ-профиль",
            "Бот проанализирует группу и создаст персонализированный промпт",
            bool(ai_desc),
            f"/miniapp/group/{group_id}",
        ),
        (
            "sources",
            "📡 Добавить источники контента",
            "RSS, VK-группы или сайты для автоматического парсинга",
            len(sources) > 0,
            f"/miniapp/group/{group_id}",
        ),
        (
            "autopost",
            "📝 Включить автопостинг",
            "Бот будет сам писать и публиковать посты из источников",
            autopost,
            f"/miniapp/group/{group_id}",
        ),
        (
            "widget",
            "🏆 Установить виджет",
            "Рейтинг топ-участников на странице группы",
            widget,
            f"/miniapp/group/{group_id}",
        ),
        (
            "telegram",
            "📨 Подключить Telegram",
            "Автоматический кросс-постинг в Telegram-канал",
            telegram,
            f"/miniapp/group/{group_id}",
        ),
    ]

    done_count = sum(1 for _, _, _, done, _ in steps)
    total = len(steps)
    pct = int(done_count / total * 100)

    steps_html = ""
    for key, title, desc, done, link in steps:
        icon = "✅" if done else "⬜"
        opacity = "0.6" if done else "1"
        steps_html += f"""
        <a href="{link}" style="text-decoration:none;color:inherit;opacity:{opacity};">
            <div style="display:flex;align-items:flex-start;gap:10px;padding:12px 0;border-bottom:1px solid #f0f0f0;">
                <div style="font-size:1.2rem;line-height:1;padding-top:2px;">{icon}</div>
                <div>
                    <div style="font-weight:600;font-size:0.9rem;">{title}</div>
                    <div style="font-size:0.78rem;color:#888;">{desc}</div>
                </div>
            </div>
        </a>
        """

    nav = _bottom_nav("settings", group_id, True)

    content = f"""
    <div class="card" style="background:linear-gradient(135deg,#2688EB,#1565c0);color:white;text-align:center;">
        <div style="font-size:1.5rem;margin-bottom:4px;">🚀</div>
        <h2 style="font-size:1.1rem;font-weight:700;">Настройка бота</h2>
        <p style="opacity:0.85;font-size:0.8rem;">Выполните шаги ниже для полной настройки</p>
        <div style="margin-top:12px;">
            <div style="background:rgba(255,255,255,0.2);border-radius:8px;height:8px;overflow:hidden;">
                <div style="background:white;height:100%;width:{pct}%;border-radius:8px;transition:width 0.5s;"></div>
            </div>
            <div style="font-size:0.75rem;opacity:0.8;margin-top:4px;">{done_count} из {total} · {pct}%</div>
        </div>
    </div>

    <div class="card">
        {steps_html}
    </div>

    <a href="/miniapp/group/{group_id}" class="btn" style="display:block;text-align:center;">
        Перейти к настройкам →
    </a>
    {nav}
    """
    return HTMLResponse(_miniapp_html("Настройка", content, body_class="has-nav"))


# ─── Entry point ──────────────────────────────────────────────────────────────


def _admin_key_card(auto_renew: bool = False) -> str:
    """Кнопка «🔑 Личный ключ»: VKWebAppGetAuthToken c wall/photos/groups.

    Здесь, на стартовой, потому что её VK открывает сам — Bridge работает и на
    Android (остальные страницы мини-аппа там уходят во внешний браузер)."""
    if not settings.VK_MINIAPP_ID:
        return '<div class="card">Личный ключ доступен через панель управления.</div>'
    app_id = settings.VK_MINIAPP_ID
    return f"""
    <div class="card">
        <div class="card-title">🔑 Личный ключ админа</div>
        <p style="font-size:0.8rem;color:#888;margin-bottom:10px;">
            Чтобы бот сам загружал фото к постам, удалял нарушения, банил и закреплял —
            этого ключ сообщества VK не умеет.
        </p>
        <button class="btn" onclick="connectAdminKey(false)">Подключить</button>
        <p id="akey-status" style="font-size:0.8rem;color:#888;margin-top:8px;"></p>
    </div>
    <script>
    function connectAdminKey(renew) {{
        var st = document.getElementById('akey-status');
        if (typeof vkBridge === 'undefined' || !vkBridge.isEmbedded()) {{
            st.textContent = 'Откройте приложение внутри ВКонтакте: https://vk.com/app{app_id}';
            return;
        }}
        st.textContent = renew ? 'Продлеваю личный ключ (VK выдаёт его на сутки)...' : 'Запрос прав у ВКонтакте...';
        Promise.race([
            vkBridge.send('VKWebAppGetAuthToken', {{app_id: {app_id}, scope: 'wall,photos,groups'}}),
            new Promise(function(_, reject) {{
                setTimeout(function() {{ reject(new Error('VK не ответил за 30 с')); }}, 30000);
            }})
        ])
        .then(function(r) {{
            st.textContent = 'Проверка ключа...';
            var fd = new FormData();
            fd.append('access_token', r.access_token || '');
            fd.append('scope', r.scope || '');
            fd.append('renew', renew ? '1' : '0');
            if (r.expires) fd.append('expires', r.expires);
            const send = () => fetch('/miniapp/admin-key', {{
                method:'POST',body:fd,headers:{{'X-Requested-With':'XMLHttpRequest'}}
            }}).then(x=>x.json());
            if (renew) return send();
            fd.append('preview','1');
            return send().then(function(list) {{
                if (!list.groups) return list;
                fd.delete('preview');
                for (const [id,name] of list.groups) {{
                    if(confirm('Подключить или заменить личный ключ для '+name+' (id '+id+')?'))
                        fd.append('selected',id);
                }}
                if(!fd.has('selected')) return {{error:'Отменено'}};
                return send();
            }});
        }})
        .then(function(d) {{
            if (d.ok) {{
                st.textContent = '✓ Подключён для: ' + d.groups.join(', ')
                    + (d.missing && d.missing.length ? ' (VK не дал: ' + d.missing.join(', ') + ')' : '');
                showToast('Личный ключ подключён');
            }} else {{
                st.textContent = 'Не подключён: ' + (d.error || 'неизвестная ошибка');
            }}
        }})
        .catch(function(e) {{
            if (e && e.error_data && e.error_data.error_code === 4) {{
                st.textContent = 'Отменено';
            }} else {{
                st.textContent = 'Ошибка: ' + (e && e.error_data
                    ? (e.error_data.error_reason || JSON.stringify(e.error_data))
                    : ((e && e.message) || 'неизвестная'));
            }}
        }});
    }}
    {"document.addEventListener('DOMContentLoaded', function() { connectAdminKey(true); });" if auto_renew else ""}
    </script>
    """


def _widget_install_script() -> str:
    """JS установки виджета через VK Bridge — общий для стартовой страницы и ⚙️.

    На Android VK держит внутри себя только стартовую страницу (её он открывает
    сам по launch-параметрам), а любая ссылка из мини-аппа уходит во внешний
    Chrome, где Bridge мёртв. Поэтому с телефона кнопка работает только там."""
    app_id = settings.VK_MINIAPP_ID or 0
    return f"""
    <script>
    // Каждый шаг установки — в журнал сервиса: Bridge работает на телефоне,
    // и без этого сбой серверу не виден.
    function widgetLog(groupId, step, error, env) {{
        var fd = new FormData();
        fd.append('step', step);
        if (error) fd.append('error', typeof error === 'string' ? error : JSON.stringify(error));
        if (env) fd.append('env', JSON.stringify(env));
        return fetch('/miniapp/group/' + groupId + '/widget/client-log', {{
            method: 'POST', body: fd,
            headers: {{'X-Requested-With': 'XMLHttpRequest'}}
        }}).catch(function() {{}});
    }}

    function installWidget(groupId, statusId) {{
        var statusEl = document.getElementById(statusId);
        var step = 'token';
        var openInVk = 'Страница открыта вне ВКонтакте. С телефона: закройте её, откройте приложение '
            + 'заново и нажмите «🏆 Виджет» у группы на первом экране. Или на компьютере: '
            + 'https://vk.com/app{app_id}_-' + groupId;
        if (typeof vkBridge === 'undefined') {{
            statusEl.textContent = 'Ошибка: VK Bridge не загрузился. ' + openInVk;
            widgetLog(groupId, 'bridge', 'vkBridge undefined');
            return;
        }}
        widgetLog(groupId, 'start', '', {{
            embedded: vkBridge.isEmbedded(), webview: vkBridge.isWebView(),
            iframe: vkBridge.isIframe(), ua: navigator.userAgent.slice(0, 160)
        }});
        // Вне VK (обычная вкладка браузера) Bridge некому ответить — запрос висит вечно.
        if (!vkBridge.isEmbedded()) {{
            statusEl.textContent = openInVk;
            widgetLog(groupId, 'bridge', 'страница открыта не внутри VK');
            return;
        }}
        statusEl.textContent = 'Запрос прав на виджет...';

        // 1. Токен с правом app_widget. Если клиент VK метод не поддерживает,
        let pendingToken;
        Promise.race([
            vkBridge.send('VKWebAppGetCommunityToken', {{
                app_id: {app_id},
                group_id: groupId,
                scope: 'app_widget'
            }}),
            new Promise(function(_, reject) {{
                setTimeout(function() {{ reject(new Error('VK не ответил на запрос прав за 20 с')); }}, 20000);
            }})
        ])
        .then(function(tokenResult) {{
            pendingToken = tokenResult.access_token;
            if (!pendingToken) throw new Error('Нет ключа');
            step = 'code';
            statusEl.textContent = 'Подготовка виджета...';
            return fetch('/miniapp/group/' + groupId + '/widget/code')
                .then(function(r) {{ return r.json(); }});
        }})
        .then(function(data) {{
            if (data.error) throw new Error(data.error);
            step = 'preview';
            statusEl.textContent = 'Открытие диалога VK...';
            return vkBridge.send('VKWebAppShowCommunityWidgetPreviewBox', {{
                group_id: groupId,
                type: data.type,
                code: data.code
            }});
        }})
        .then(function(result) {{
            if (!result || result.result !== true) throw new Error('Установка не подтверждена');
            step = 'save';
            var fd = new FormData();
            fd.append('widget_token', pendingToken);
            return fetch('/miniapp/group/' + groupId + '/widget/save-token', {{
                method:'POST',body:fd
            }}).then(function(r) {{ return r.json(); }});
        }})
        .then(function(saveResult) {{
            if (!saveResult.ok) throw new Error('Токен не сохранён');
            widgetLog(groupId, 'done');
            statusEl.textContent = 'Виджет установлен!';
            showToast('Виджет установлен!');
        }})
        .catch(function(e) {{
            console.error('Widget install error:', e);
            widgetLog(groupId, step, e && e.error_data ? e : ((e && e.message) || String(e)));
            if (e && e.error_data && e.error_data.error_code === 4) {{
                statusEl.textContent = 'Отменено пользователем';
            }} else {{
                statusEl.textContent = 'Ошибка: ' + (e.error_data ? e.error_data.error_reason : (e.message || 'неизвестная'))
                    + (step === 'token' ? '. ' + openInVk : '');
            }}
        }});
    }}
    </script>
    """

@router.get("/miniapp")
async def miniapp_entry(request: Request):
    launch = verify_vk_launch_params(dict(request.query_params))
    response = await _entry(request, launch)
    if launch:
        secure = settings.BASE_URL.startswith("https://")
        response.set_cookie(
            "vkmini",
            create_miniapp_token(launch.vk_user_id, launch.vk_group_id),
            path="/miniapp",
            max_age=86400,
            secure=secure,
            httponly=True,
            samesite="none" if secure else "lax",
        )
    return response


async def _entry(request, launch):
    """Entry point — VK opens this URL with launch params."""
    if not launch:
        # Fallback: уже выданный токен — используем как есть, БЕЗ продления:
        # раньше /miniapp?token=<старый> выпускал новый на 24 ч, и токен жил вечно.
        auth = _get_auth(request)
        if not auth:
            return _error_page("Не удалось проверить подпись VK. Откройте приложение из группы ВКонтакте.")
        vk_user_id = auth["uid"]
        vk_group_id = auth.get("gid", 0)

    else:
        vk_user_id = launch.vk_user_id
        vk_group_id = launch.vk_group_id

    # If opened from a specific group
    if vk_group_id:
        group = await get_group(vk_group_id)
        if group:
            # Admin opening for first time? Show onboarding
            if group.admin_vk_id == vk_user_id:
                from core.onboarding import is_onboarding_needed

                if await is_onboarding_needed(vk_group_id):
                    return RedirectResponse(f"/miniapp/onboarding?gid={vk_group_id}", status_code=303)
            # Regular flow — profile page
            return RedirectResponse(f"/miniapp/profile?gid={vk_group_id}", status_code=303)

    # Otherwise show all groups this admin manages
    groups = await get_groups_by_admin(vk_user_id)
    from core.admin_key import needs_renewal
    key_card = _admin_key_card(auto_renew=await needs_renewal(vk_user_id))

    if not groups:
        # Админ группы, которую подключал кто-то другой, тоже может дать боту
        # свой личный ключ — поэтому карточка «🔑» есть и здесь.
        content = f"""
        <div class="card" style="text-align:center; padding:32px;">
            <p style="font-size:1.1rem; font-weight:600; margin-bottom:8px;">Нет подключённых групп</p>
            <p style="color:#888; margin-bottom:16px;">Подключите группу через панель управления</p>
            <a href="/api/vk/oauth" target="_blank" class="btn">Подключить группу</a>
        </div>
        {key_card}
        """
        return HTMLResponse(_miniapp_html("VKAdmin", content))

    # Даже при одной группе админ попадает сюда, а не в профиль: с Android
    # только отсюда можно поставить виджет (см. _widget_install_script).

    groups_html = ""
    for g in groups:
        name = escape(g.group_name or f"Группа {g.group_id}")
        groups_html += f"""
        <div class="card">
            <div class="group-card">
                <div class="group-info">
                    <h3>{name}</h3>
                    <p>ID: {g.group_id} <span class="badge">{"Callback настроен" if g.callback_state == "configured" else "Проверьте Callback"}</span></p>
                </div>
                <div style="display:flex;gap:6px;">
                    <a href="/miniapp/profile?gid={g.group_id}" class="btn btn-sm">Открыть</a>
                    <a href="/miniapp/group/{g.group_id}" class="btn btn-sm" style="background:#455a64;">⚙️</a>
                    <button class="btn btn-sm" style="background:#f57c00;" onclick="installWidget({g.group_id}, 'wstatus-{g.group_id}')">🏆 Виджет</button>
                </div>
            </div>
            <p id="wstatus-{g.group_id}" style="font-size:0.78rem;color:#888;margin-top:6px;"></p>
        </div>
        """

    content = f"""
    <div class="card" style="background: linear-gradient(135deg, #2688EB, #1f7ad8); color: white; border-radius: 10px;">
        <h2 style="font-size: 1.1rem; font-weight: 700;">🤖 VKAdmin</h2>
        <p style="opacity: 0.85; font-size: 0.85rem;">AI-администратор ваших групп</p>
    </div>
    {groups_html}
    {key_card}
    {_widget_install_script()}
    """
    return HTMLResponse(_miniapp_html("VKAdmin", content))


# ─── Group settings ───────────────────────────────────────────────────────────

@router.get("/miniapp/group/{group_id}")
async def miniapp_group_settings(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла. Откройте приложение заново.")

    vk_user_id = auth["uid"]

    group = await get_group(group_id)
    if not group:
        return _error_page("Группа не найдена")
    if group.admin_vk_id != vk_user_id:
        return _error_page("У вас нет доступа к этой группе")

    # Group settings into tabs
    TAB_MAP = {
        "Искусственный интеллект": "ai",
        "ИИ-профиль группы": "ai",
        "Модерация": "ai",
        "Автопостинг": "content",
        "Приветствие новых участников": "content",
        "Контент-план": "content",
        "Виджет-лидерборд": "widget",
        "Telegram кросс-постинг": "integrations",
    }
    tab_sections = {"ai": "", "content": "", "widget": "", "integrations": ""}

    for section in SETTINGS_SCHEMA:
        items_html = ""
        for s in section["settings"]:
            key = s["key"]
            current_value = await get_setting(group_id, key, s.get("default", ""))
            control = _render_miniapp_control(group_id, s, current_value)
            items_html += f"""
            <div class="setting">
                <div class="setting-label">{s['label']}</div>
                <div class="setting-desc">{s['description']}</div>
                <div class="setting-control">{control}</div>
            </div>
            """

        card = f"""
        <div class="card">
            <div class="card-title">{section['icon']} {section['title']}</div>
            {items_html}
        </div>
        """
        tab_key = TAB_MAP.get(section["title"], "ai")
        tab_sections[tab_key] += card

    connected = await get_setting(group_id, "telegram_enabled") == "true"
    channel = escape(await get_setting(group_id, "telegram_chat_id"))
    tab_sections["integrations"] = f"""
    <div class="card"><div class="card-title">Telegram</div>
    <p>{"Включён" if connected else "Выключен"} {channel}</p>
    <form method="post" action="/miniapp/group/{group_id}/telegram">
    <input type="password" name="bot" autocomplete="off" placeholder="Токен своего бота">
    <input type="text" name="channel" placeholder="@канал или ID">
    <button class="btn btn-sm" name="action" value="connect">Включить кросс-постинг</button>
    <button class="btn btn-sm" name="action" value="disconnect">Отключить</button>
    </form></div>"""
    # Content sources
    sources = await get_content_sources(group_id)
    sources_rows = ""
    if sources:
        for s in sources:
            type_class = {"rss": "rss", "vk_group": "vk", "api": "api", "web": "web"}.get(s.source_type, "api")
            type_label = {"rss": "RSS", "vk_group": "VK", "api": "API", "web": "Сайт"}.get(s.source_type, s.source_type)
            sources_rows += f"""
            <tr>
                <td><span class="source-type source-type-{type_class}">{escape(type_label)}</span></td>
                <td><span class="source-url">{escape(s.source_url)}</span><br>{escape(s.last_result or "нет проверок")} · {s.last_success_at or "нет успешных загрузок"}</td>
                <td>
                    <form method="POST" action="/miniapp/group/{group_id}/sources/delete"
                          onsubmit="return confirm('Удалить?');">
                        <input type="hidden" name="source_id" value="{s.id}">
                        <button type="submit" class="btn-delete">✕</button>
                    </form>
                </td>
            </tr>
            """
        sources_table = f"""
        <table class="source-table">
            <thead><tr><th>Тип</th><th>Адрес</th><th></th></tr></thead>
            <tbody>{sources_rows}</tbody>
        </table>
        """
    else:
        sources_table = '<p class="source-empty">Нет источников. Добавьте RSS, VK или API.</p>'

    sources_html = f"""
    <div class="card">
        <div class="card-title">📡 Источники контента</div>
        {sources_table}
        <form method="POST" action="/miniapp/group/{group_id}/sources/add" class="source-add">
            <div class="form-group">
                <label>Тип</label>
                <select name="source_type" style="width:100px;">
                    <option value="rss">RSS</option>
                    <option value="web">Сайт</option>
                    <option value="vk_group">VK</option>
                    <option value="api">API</option>
                </select>
            </div>
            <div class="form-group" style="flex:1;">
                <label>Адрес</label>
                <input type="text" name="source_url" placeholder="URL или имя группы" required>
            </div>
            <button type="submit" class="btn btn-sm">+</button>
        </form>
        <p class="hint">Бот читает источники и пишет статьи на основе реального контента</p>
    </div>
    """

    # Content tasks
    tasks = await get_content_tasks(group_id)
    tasks_rows = ""
    if tasks:
        for t in tasks:
            last = t.last_run_at.strftime("%d.%m %H:%M") if t.last_run_at else "никогда"
            type_labels = {"patch_notes": "Патч-ноты", "article": "Статья", "digest": "Дайджест"}
            type_label = type_labels.get(t.task_type, t.task_type)
            tasks_rows += f"""
            <tr>
                <td><span class="source-type source-type-api">{escape(type_label)}</span></td>
                <td><span class="source-url">{escape(t.source_url or "—")}</span></td>
                <td style="font-size:0.75rem;color:#888;">{escape(t.schedule_cron)}</td>
                <td style="font-size:0.75rem;color:#888;">{last}</td>
                <td>
                    <form method="POST" action="/miniapp/group/{group_id}/tasks/delete"
                          onsubmit="return confirm('Удалить?');">
                        <input type="hidden" name="task_id" value="{t.id}">
                        <button type="submit" class="btn-delete">✕</button>
                    </form>
                </td>
            </tr>
            """
        tasks_table = f"""
        <table class="source-table">
            <thead><tr><th>Тип</th><th>Источник</th><th>Расписание</th><th>Последний</th><th></th></tr></thead>
            <tbody>{tasks_rows}</tbody>
        </table>
        """
    else:
        tasks_table = '<p class="source-empty">Нет автозадач. Добавьте, чтобы бот сам писал контент по расписанию.</p>'

    tasks_html = f"""
    <div class="card">
        <div class="card-title">📋 Контент-задачи</div>
        {tasks_table}
        <form method="POST" action="/miniapp/group/{group_id}/tasks/add" class="source-add">
            <div class="form-group">
                <label>Тип</label>
                <select name="task_type" style="width:120px;">
                    <option value="article">Статья</option>
                    <option value="digest">Дайджест</option>
                </select>
            </div>
            <div class="form-group" style="flex:1;">
                <label>Источник (URL)</label>
                <input type="text" name="source_url" placeholder="https://ваш-сайт.ру/news">
            </div>
            <div class="form-group">
                <label>Расписание (cron)</label>
                <input type="text" name="schedule_cron" placeholder="0 18 * * 5" style="width:120px;" required>
            </div>
            <button type="submit" class="btn btn-sm">+</button>
        </form>
        <p class="hint">Cron: мин час день мес день_недели. Пример: 0 18 * * 5 = пятница 18:00 UTC</p>
    </div>
    """

    # AI refresh button
    ai_desc = await get_setting(group_id, "group_description") or await get_setting(
        group_id, "ai_group_description"
    )
    ai_status = f'<span style="color:#2e7d32;">Настроен: {escape(ai_desc[:80])}...</span>' if ai_desc else '<span style="color:#d32f2f;">Не настроен — нажмите кнопку ниже</span>'

    ai_refresh_html = f"""
    <div class="card">
        <div class="card-title">🔄 ИИ-профиль</div>
        <p style="font-size:0.85rem;margin-bottom:10px;">{ai_status}</p>
        <p style="font-size:0.78rem;color:#888;margin-bottom:12px;">
            Бот сканирует группу (описание, посты) и настраивает свою личность,
            правила модерации и темы контента автоматически.
        </p>
        <form method="POST" action="/miniapp/group/{group_id}/ai-refresh">
            <button type="submit" class="btn">Обновить ИИ-профиль</button>
        </form>
    </div>
    """

    # Widget install section
    widget_enabled = (await get_setting(group_id, "widget_enabled", "false")).lower() == "true"
    widget_status = '<span style="color:#2e7d32;">✓ Включён</span>' if widget_enabled else '<span style="color:#888;">Выключен</span>'

    toggle_widget = ""
    if await get_setting(group_id,"widget_token"):
        toggle_widget = f"""<form method="post" action="/miniapp/group/{group_id}/widget/toggle">
            <button class="btn btn-sm" name="enabled" value="{'false' if widget_enabled else 'true'}">
            {'Выключить' if widget_enabled else 'Включить'} обновления</button></form>"""
    widget_html = f"""
    <div class="card">
        <div class="card-title">🏆 Виджет-лидерборд</div>
        <p style="font-size:0.85rem;margin-bottom:6px;">Статус: {widget_status}</p>
        <p style="font-size:0.78rem;color:#888;margin-bottom:12px;">
            Виджет показывает рейтинг топ-участников прямо на странице группы.
            При включённой геймификации участники получают XP за комментарии, лайки и репосты.
        </p>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn" onclick="installWidget({group_id}, 'widget-status')">Установить виджет</button>
            <button class="btn" style="background:#4caf50;" onclick="refreshWidget()">Обновить данные</button>
        </div>
        {toggle_widget}
        <p id="widget-status" style="font-size:0.8rem;color:#888;margin-top:8px;"></p>
    </div>
    {_widget_install_script()}
    <script>
    function refreshWidget() {{
        var statusEl = document.getElementById('widget-status');
        statusEl.textContent = 'Обновление...';
        fetch('/miniapp/group/{group_id}/widget/refresh', {{method: 'POST'}})
            .then(function(r) {{ return r.json(); }})
            .then(function(data) {{
                if (data.ok) {{
                    statusEl.innerHTML = '<span style="color:#2e7d32;">✓ ' + (data.message || 'Виджет обновлён') + '</span>';
                    showToast('Виджет обновлён!');
                }} else {{
                    statusEl.innerHTML = '<span style="color:#c62828;">' + (data.error || 'Не удалось обновить') + '</span>';
                }}
            }})
            .catch(function() {{ statusEl.textContent = 'Ошибка сети'; }});
    }}
    </script>
    """

    name = escape(group.group_name or f"Группа {group_id}")
    nav = _bottom_nav("settings", group_id, True)

    content = f"""
    <div class="card" style="background: linear-gradient(135deg, #2688EB, #1f7ad8); color: white;">
        <h2 style="font-size: 1rem; font-weight: 700;">⚙️ {name}</h2>
        <p style="opacity: 0.85; font-size: 0.8rem;">ID: {group_id} · Настройки</p>
    </div>

    <div style="display:flex;gap:6px;margin-bottom:8px;overflow-x:auto;">
        <a href="/miniapp/admin/create-post?gid={group_id}" class="btn btn-sm" style="white-space:nowrap;">✏️ Пост</a>
        <a href="/miniapp/admin/calendar?gid={group_id}" class="btn btn-sm" style="white-space:nowrap;background:#7b1fa2;">📅 План</a>
        <a href="/miniapp/admin/analytics?gid={group_id}" class="btn btn-sm" style="white-space:nowrap;background:#0d47a1;">📊 Стата</a>
        <a href="/miniapp/admin/suggestions?gid={group_id}" class="btn btn-sm" style="white-space:nowrap;background:#f57c00;">📝 Предложка</a>
        <a href="/miniapp/admin/newsletter?gid={group_id}" class="btn btn-sm" style="white-space:nowrap;background:#d32f2f;">📨 Рассылка</a>
    </div>

    <div class="settings-tabs">
        <button class="settings-tab active" onclick="switchTab('ai')">🤖 ИИ</button>
        <button class="settings-tab" onclick="switchTab('content')">📝 Контент</button>
        <button class="settings-tab" onclick="switchTab('widget')">🏆 Виджет</button>
        <button class="settings-tab" onclick="switchTab('integrations')">🔗 Связи</button>
    </div>

    <div id="tab-ai" class="tab-content active">
        {tab_sections["ai"]}
        {ai_refresh_html}
    </div>

    <div id="tab-content" class="tab-content">
        {tab_sections["content"]}
        {sources_html}
        {tasks_html}
    </div>

    <div id="tab-widget" class="tab-content">
        {tab_sections["widget"]}
        {widget_html}
    </div>

    <div id="tab-integrations" class="tab-content">
        {tab_sections["integrations"]}
    </div>

    <script>
    function switchTab(name) {{
        document.querySelectorAll('.tab-content').forEach(function(el) {{ el.classList.remove('active'); }});
        document.querySelectorAll('.settings-tab').forEach(function(el) {{ el.classList.remove('active'); }});
        document.getElementById('tab-' + name).classList.add('active');
        event.target.classList.add('active');
    }}
    </script>
    {nav}
    """
    return HTMLResponse(_miniapp_html(name, content, body_class="has-nav"))


def _render_miniapp_control(group_id: int, setting: dict, current_value: str) -> str:
    """Render input control for Mini App."""
    key = setting["key"]
    stype = setting.get("type", "text")
    action = f"/miniapp/group/{group_id}/settings"

    if stype == "toggle":
        checked = "checked" if current_value.lower() == "true" else ""
        return f"""
        <form method="POST" action="{action}" onsubmit="return ajaxSubmit(this)" style="display:flex;align-items:center;gap:8px;">
            <input type="hidden" name="key" value="{key}">
            <input type="hidden" name="value" value="false">
            <label class="toggle">
                <input type="checkbox" name="value" value="true" {checked} onchange="ajaxSubmit(this.form)">
                <span class="toggle-slider"></span>
            </label>
        </form>
        """

    if stype == "select":
        opts_html = ""
        for val, label in setting.get("options", []):
            selected = "selected" if val == current_value else ""
            opts_html += f'<option value="{val}" {selected}>{label}</option>'
        return f"""
        <form method="POST" action="{action}" onsubmit="return ajaxSubmit(this)">
            <input type="hidden" name="key" value="{key}">
            <select name="value" onchange="ajaxSubmit(this.form)">{opts_html}</select>
        </form>
        """

    if stype == "textarea":
        placeholder = setting.get("placeholder", "")
        return f"""
        <form method="POST" action="{action}" onsubmit="return ajaxSubmit(this)">
            <input type="hidden" name="key" value="{key}">
            <textarea name="value" placeholder="{escape(placeholder)}"
                      onfocus="this.nextElementSibling.classList.add('show')">{escape(current_value)}</textarea>
            <button type="submit" class="save-btn">Сохранить</button>
        </form>
        """

    placeholder = setting.get("placeholder", "")
    return f"""
    <form method="POST" action="{action}" onsubmit="return ajaxSubmit(this)">
        <input type="hidden" name="key" value="{key}">
        <input type="text" name="value" value="{escape(current_value, quote=True)}" placeholder="{escape(placeholder, quote=True)}"
               onfocus="this.nextElementSibling.classList.add('show')">
        <button type="submit" class="save-btn">Сохранить</button>
    </form>
    """


# ─── Actions ──────────────────────────────────────────────────────────────────

@router.post("/miniapp/group/{group_id}/settings")
async def miniapp_update_setting(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Сессия истекла"}, status_code=401)
        return _error_page("Сессия истекла")

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Нет доступа"}, status_code=403)
        return _error_page("Нет доступа")

    form = await request.form()
    key = str(form.get("key", "")).strip()
    values = form.getlist("value")
    value = str(values[-1]).strip() if values else ""

    if key not in MINIAPP_SETTING_KEYS or not valid_setting(key, value):
        logger.warning(f"Mini App: rejected setting key {key!r} for group {group_id}")
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JSONResponse({"error": "Недопустимая настройка"}, status_code=400)
        return _error_page("Недопустимая настройка")

    await set_setting(group_id, key, value)

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JSONResponse({"ok": True})

    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", status_code=303)


@router.post("/miniapp/group/{group_id}/sources/add")
async def miniapp_add_source(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла")

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return _error_page("Нет доступа")

    form = await request.form()
    source_type = str(form.get("source_type", "rss")).strip()
    source_url = str(form.get("source_url", "")).strip()
    filter_keywords = str(form.get("filter_keywords", "")).strip()

    if source_url:
        await add_content_source(group_id, source_type, source_url, filter_keywords)

    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", status_code=303)


@router.post("/miniapp/group/{group_id}/tasks/add")
async def miniapp_add_task(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла")

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return _error_page("Нет доступа")

    form = await request.form()
    task_type = str(form.get("task_type", "article")).strip()
    source_url = str(form.get("source_url", "")).strip()
    schedule_cron = str(form.get("schedule_cron", "")).strip()

    if (
        task_type not in {"article", "digest"}
        or not source_url.startswith(("http://", "https://"))
        or not schedule_cron
    ):
        return _error_page("Укажите тип задачи, URL и расписание")
    if schedule_cron:
        try:
            from croniter import croniter
            croniter(schedule_cron)
        except Exception:
            return _error_page(f"Неверный cron: {escape(schedule_cron)}")

        name = f"{task_type}_{digest([source_url, schedule_cron])[:16]}"
        if any(t.name == name for t in await get_content_tasks(group_id)):
            return _error_page("Задача уже существует")
        await create_content_task(
            group_id=group_id, name=name, task_type=task_type,
            schedule_cron=schedule_cron, source_url=source_url,
        )

    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", status_code=303)


@router.post("/miniapp/group/{group_id}/tasks/delete")
async def miniapp_delete_task(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла")

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return _error_page("Нет доступа")

    form = await request.form()
    task_id = int(form.get("task_id", 0))
    if task_id:
        await delete_content_task(task_id, group_id)

    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", status_code=303)


@router.post("/miniapp/group/{group_id}/ai-refresh")
async def miniapp_ai_refresh(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла")

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return _error_page("Нет доступа")

    from core.crypto import decrypt_token
    from core.group_setup import setup_group_ai

    try:
        vk_token = decrypt_token(group.access_token)
        if not await setup_group_ai(group_id, vk_token):
            return _error_page("Не удалось обновить профиль")
    except Exception:
        return _error_page("Не удалось обновить профиль")

    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", status_code=303)


@router.post("/miniapp/group/{group_id}/sources/delete")
async def miniapp_delete_source(request: Request, group_id: int):
    auth = _get_auth(request)
    if not auth:
        return _error_page("Сессия истекла")

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return _error_page("Нет доступа")

    form = await request.form()
    source_id = int(form.get("source_id", 0))
    if source_id:
        await delete_content_source(source_id, group_id)

    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", status_code=303)


# ─── Widget API ────────────────────────────────────────────────────────────

@router.post("/miniapp/group/{group_id}/widget/toggle")
async def toggle_widget_refresh(request:Request,group_id:int):
    if err:=_admin_check(_get_auth(request),await get_group(group_id)):
        return _error_page(err)
    enabled=(await request.form()).get("enabled")
    if enabled not in ("true","false") or not await get_setting(group_id,"widget_token"):
        return _error_page("Сначала установите виджет")
    await set_setting(group_id,"widget_enabled",enabled)
    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved",303)


@router.post("/miniapp/group/{group_id}/widget/save-token")
async def miniapp_widget_save_token(request: Request, group_id: int):
    """Save the widget token (app_widget scope) obtained via VKWebAppGetCommunityToken."""
    auth = _get_auth(request)
    if not auth:
        return JSONResponse({"error": "Сессия истекла"}, status_code=401)

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return JSONResponse({"error": "Нет доступа"}, status_code=403)

    form = await request.form()
    widget_token = str(form.get("widget_token", "")).strip()
    if not widget_token:
        return JSONResponse({"error": "Токен не передан"}, status_code=400)

    from database.service import set_many_settings

    await set_many_settings({group_id: {"widget_token": widget_token, "widget_enabled": "true"}})
    logger.info(f"Widget token saved for group {group_id}")
    return JSONResponse({"ok": True})


@router.post("/miniapp/admin-key")
async def miniapp_admin_key(request: Request):
    """Личный ключ админа из VKWebAppGetAuthToken (кнопка на первом экране).

    VK ID нашему приложению выдаёт только базовые права (vkid.personal_info),
    а мини-приложение просит у VK ключ пользователя сразу с wall/photos/groups.
    Ключ приходит из браузера — поэтому проверяем: он того, кто вошёл, VK
    подтверждает его админство, нужные права действительно выданы."""
    from core import admin_key

    auth = _get_auth(request)
    if not auth:
        return JSONResponse({"error": "Сессия истекла"}, status_code=401)
    # Не только тот, кто подключал группу: любой её админ, которого подтвердит
    # VK (connect_admin_key сверяет владельца ключа и groups.get filter=admin).
    uid = int(auth["uid"])

    form = await request.form()
    token = str(form.get("access_token", "")).strip()
    scope = str(form.get("scope", "")).strip()
    raw_expires = str(form.get("expires", "") or "0")
    if not token:
        return JSONResponse({"error": "VK не передал ключ"}, status_code=400)
    missing = admin_key.missing_rights(scope)
    if len(missing) == len(admin_key.REQUIRED_RIGHTS):
        return JSONResponse({"error": f"VK не выдал нужные права ({', '.join(missing)}). "
                                      "Нажмите ещё раз и разрешите доступ."}, status_code=400)

    try:
        expires = int(float(raw_expires))
    except (ValueError, OverflowError):
        return JSONResponse({"error": "Некорректный срок"}, 400)
    if expires < 0:
        return JSONResponse({"error": "Срок ключа истёк"}, 400)
    if expires > 1_000_000_000:  # пришло время истечения, а не срок
        expires -= int(time.time())
        if expires <= 0:
            return JSONResponse({"error": "Срок ключа истёк"}, 400)
    tokens = admin_key.TokenSet(
        access_token=token,
        refresh_token="",
        device_id="",
        expires_in=min(expires, 86400) if expires > 0 else 86400,
        user_id=uid,
        scope=scope,
    )
    try:
        selected = {int(v) for v in form.getlist("selected") if str(v).isdecimal()}
        preview = form.get("preview") == "1"
        renew = form.get("renew") == "1"
        if not (selected or preview or renew):
            return JSONResponse({"error": "Выберите группу"}, 400)
        connected = await admin_key.connect_admin_key(
            tokens, expected_user_id=uid, renew_only=renew, selected=selected or None, preview=preview
        )
        if preview:
            return JSONResponse({"groups": connected})
    except admin_key.AdminKeyError as e:
        logger.warning(f"Admin key via Mini App not connected: {e}")
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "groups": [name for _, name in connected], "missing": missing})


@router.post("/miniapp/group/{group_id}/widget/client-log")
async def miniapp_widget_client_log(request: Request, group_id: int):
    """Ход установки виджета с телефона админа. VK Bridge работает в браузере,
    и без этого сбой установки серверу не виден вовсе (так было с июля)."""
    auth = _get_auth(request)
    if not auth:
        return JSONResponse({"error": "Сессия истекла"}, status_code=401)

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return JSONResponse({"error": "Нет доступа"}, status_code=403)

    form = await request.form()
    step = str(form.get("step", ""))[:40]
    error = str(form.get("error", ""))[:500]
    env = str(form.get("env", ""))[:300]  # где открыта страница: внутри VK или нет
    if error:
        logger.warning(f"Widget install failed on client: group={group_id} step={step}")
        await set_setting(group_id, "widget_install_error", f"шаг «{step}»: {error}")
    else:
        logger.info(f"Widget install: group={group_id} step={step} env={env!r}")
        if step == "done":
            await set_setting(group_id, "widget_install_error", "")
    return JSONResponse({"ok": True})


@router.get("/miniapp/group/{group_id}/widget/code")
async def miniapp_widget_code(request: Request, group_id: int):
    """Return VKScript code for the widget preview dialog."""
    auth = _get_auth(request)
    if not auth:
        return JSONResponse({"error": "Сессия истекла"}, status_code=401)

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return JSONResponse({"error": "Нет доступа"}, status_code=403)

    from core.widgets import WIDGET_TYPE, build_top_widget, demo_widget_code
    from core.crypto import decrypt_token

    # Тот же код, что шлёт ежечасное обновление, — иначе после установки
    # виджет через час сменит вид. Имена резолвим ключом группы.
    try:
        token = decrypt_token(group.access_token)
    except Exception:
        token = ""
    built = await build_top_widget(group_id, token)
    code = built[0] if built else demo_widget_code(group_id)
    return JSONResponse({"type": WIDGET_TYPE, "code": code})


@router.api_route(
    "/miniapp/group/{group_id}/widget/refresh",
    methods=["POST"],
    include_in_schema=False,
)
async def miniapp_widget_refresh(request: Request, group_id: int):
    """Force-refresh the widget data."""
    auth = _get_auth(request)
    if not auth:
        return JSONResponse({"error": "Сессия истекла"}, status_code=401)

    group = await get_group(group_id)
    if not group or group.admin_vk_id != auth["uid"]:
        return JSONResponse({"error": "Нет доступа"}, status_code=403)

    if await get_setting(group_id, "widget_enabled") != "true" or not await get_setting(
        group_id, "widget_token"
    ):
        return JSONResponse({"error": "Сначала установите виджет"}, 409)

    from core.widgets import update_widget_for_group
    success, message = await update_widget_for_group(group_id)

    if success:
        return JSONResponse({"ok": True, "message": message})

    return JSONResponse({"ok": False, "error": message})


@router.post("/miniapp/group/{group_id}/telegram")
async def telegram(request: Request, group_id: int):
    import re
    from core.telegram import check_bot_token
    from database.service import set_many_settings

    if error := _admin_check(_get_auth(request), await get_group(group_id)):
        return _error_page(error)
    data = await request.form()
    bot = str(data.get("bot", "")).strip()
    channel = str(data.get("channel", "")).strip()
    if data.get("action") == "disconnect":
        await set_many_settings(
            {group_id: {"telegram_enabled": "false", "telegram_bot_token": "", "telegram_chat_id": ""}}
        )
    else:
        if (
            not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,100}", bot)
            or not re.fullmatch(r"(@[A-Za-z0-9_]{5,32}|-?[0-9]{1,20})", channel)
            or not await check_bot_token(bot)
        ):
            return _error_page("Проверьте токен Telegram и адрес канала")
        await set_many_settings(
            {group_id: {"telegram_enabled": "true", "telegram_bot_token": bot, "telegram_chat_id": channel}}
        )
    return RedirectResponse(f"/miniapp/group/{group_id}?msg=saved", 303)
