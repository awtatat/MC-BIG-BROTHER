import asyncio
import json
import os
import random
import re
import time
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from mcrcon import MCRcon

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
RCON_HOST = os.getenv("RCON_HOST")
RCON_PORT = int(os.getenv("RCON_PORT", 17583))
RCON_PASSWORD = os.getenv("RCON_PASSWORD")

if not TOKEN or not RCON_HOST or not RCON_PASSWORD:
    raise ValueError("Ошибка: не заполнены DISCORD_TOKEN, RCON_HOST или RCON_PASSWORD в .env!")

# Путь к файлам данных (/app/data используется на облачных хостингах для сохранения при рестартах)
DATA_DIR = "/app/data" if os.path.exists("/app/data") else "."
LINKS_FILE = os.path.join(DATA_DIR, "links.json")
STATS_CACHE_FILE = os.path.join(DATA_DIR, "stats_cache.json")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")

# Стандартные настройки (управляются из Discord через !настройки / !config)
DEFAULT_CONFIG = {
    # 1. ИГРА -> DISCORD: группы LuckPerms, которые выдают/снимают роль в Discord (главный источник — сервер MC)
    "mc_to_discord": {
        "vip": "1586184637611511888",
        "premium": "1586287627185954828",
        "legend": "1586287684731666544"
    },
    # 2. DISCORD -> ИГРА: роли Discord (например, бустер/медиа), которые выдают группу в LuckPerms
    "discord_to_mc": {
        "1586288636175847495": "vip+",
    },
    "excluded_top": [],
    "sync_interval_minutes": 5,
    "allow_public_stats": False,
}

# Временное хранилище кодов подтверждения: { "discord_id": {"nick": ..., "code": ..., "expires": ...} }
pending_links = {}

intents = discord.Intents.default()
intents.members = True          # Для отслеживания изменений ролей
intents.message_content = True  # Для чтения команд на "!"

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


# ==================== РАБОТА С JSON И НАСТРОЙКАМИ ====================

def load_json(filepath: str, default):
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(filepath: str, data):
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_config() -> dict:
    cfg = load_json(CONFIG_FILE, {})
    merged = DEFAULT_CONFIG.copy()
    merged.update(cfg)
    if "role_to_group" in cfg and "discord_to_mc" not in cfg:
        merged["discord_to_mc"] = cfg["role_to_group"]
    return merged


def save_config(cfg: dict):
    save_json(CONFIG_FILE, cfg)


# ==================== ОПТИМИЗИРОВАННЫЙ RCON (ПАКЕТНЫЕ ЗАПРОСЫ) ====================

def run_rcon_batch(commands_list: list[str]) -> list[tuple[bool, str]]:
    """
    Выполняет список команд в рамках ОДНОГО RCON-подключения.
    Защищено от падения всего цикла: ошибка на одной команде не прерывает остальные.
    """
    if not commands_list:
        return []

    results = []
    try:
        with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
            for cmd in commands_list:
                try:
                    resp = mcr.command(cmd)
                    print(f"[RCON] {cmd} -> {resp!r}", flush=True)
                    results.append((True, resp or ""))
                except Exception as cmd_err:
                    print(f"[RCON Ошибка команды] '{cmd}': {cmd_err}", flush=True)
                    results.append((False, ""))
    except Exception as conn_err:
        print(f"[RCON Ошибка подключения] {conn_err}", flush=True)
        # Дозаполняем оставшиеся команды статусом False, если соединение оборвалось
        while len(results) < len(commands_list):
            results.append((False, ""))

    return results


def send_rcon(command: str) -> tuple[bool, str]:
    """Одиночный запрос через общий пакетный обработчик."""
    res = run_rcon_batch([command])
    return res[0] if res else (False, "")


def parse_papi_with_mcr(mcr: MCRcon, nickname: str, placeholder: str) -> str | None:
    """Выполняет papi parse внутри уже открытого соединения MCRcon."""
    try:
        resp = mcr.command(f"papi parse {nickname} {placeholder}")
        clean_resp = re.sub(r"§[0-9a-fk-or]", "", resp or "").strip()
        if not clean_resp or clean_resp.startswith("%") or "not found" in clean_resp.lower():
            return None
        return clean_resp
    except Exception as e:
        print(f"[RCON Ошибка PAPI] {placeholder} для {nickname}: {e}", flush=True)
        return None


def send_mc_code(nickname: str, code: str) -> tuple[bool, str]:
    """Отправляет игроку личный код подтверждения в чат игры через /tellraw."""
    tellraw_json = json.dumps(
        [
            {"text": "\n[Discord] ", "color": "blue", "bold": True},
            {"text": "Ваш код подтверждения: ", "color": "white"},
            {"text": code, "color": "green", "bold": True},
            {"text": "\nВведите в Discord: ", "color": "gray"},
            {"text": f"/verify {code}", "color": "yellow"},
            {"text": " (действует 5 мин).\n", "color": "gray"},
        ],
        ensure_ascii=False,
    )
    ok, resp = send_rcon(f"tellraw {nickname} {tellraw_json}")
    if not ok:
        return False, "RCON connection failed"

    clean_resp = re.sub(r"§[0-9a-fk-or]", "", resp).strip()
    resp_lower = clean_resp.lower()

    error_markers = (
        "no player was found",
        "no entity was found",
        "не найден",
        "не найдена",
        "unknown command",
        "неизвестная команда",
    )
    if any(marker in resp_lower for marker in error_markers):
        return False, clean_resp

    return True, clean_resp


def sync_discord_to_mc(member: discord.Member, mc_nick: str):
    """Направление 1 (Discord -> Игра): выдает/снимает группы в MC одним RCON-соединением."""
    cfg = get_config()
    d2m = cfg.get("discord_to_mc", {})
    if not d2m:
        return

    member_role_ids = {str(role.id) for role in member.roles}
    cmds = []
    for role_id_str, lp_group in d2m.items():
        if role_id_str in member_role_ids:
            cmds.append(f"lp user {mc_nick} parent add {lp_group}")
        else:
            cmds.append(f"lp user {mc_nick} parent remove {lp_group}")

    run_rcon_batch(cmds)


def query_single_player_sync(uid: str, mc_nick: str, m2d_groups: list[str], update_stats: bool) -> tuple[dict | None, dict[str, bool]]:
    """
    Синхронно собирает статистику и статусы групп ОДНОГО игрока за ОДНО RCON-подключение.
    Возвращает (обновленная_стата_или_None, {группа_LP: состоит_ли}).
    """
    stats_result = None
    group_states: dict[str, bool] = {}

    try:
        with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
            if update_stats:
                # Запрашиваем все 4 показателя статистики одной короткой строкой papi parse
                combo_placeholder = "%statistic_player_kills%|%statistic_deaths%|%statistic_seconds_played%|%luckperms_primary_group_name%"
                raw_combo = parse_papi_with_mcr(mcr, mc_nick, combo_placeholder)
                if raw_combo and "|" in raw_combo:
                    parts = raw_combo.split("|")
                    if len(parts) == 4:
                        stats_result = {
                            "kills": int(parts[0]) if parts[0].isdigit() else None,
                            "deaths": int(parts[1]) if parts[1].isdigit() else None,
                            "seconds": int(parts[2]) if parts[2].isdigit() else None,
                            "rank": parts[3] if parts[3] and not parts[3].startswith("%") else None,
                        }

            # Проверяем группы LuckPerms для направления Игра -> Discord
            for grp in m2d_groups:
                in_grp_raw = parse_papi_with_mcr(mcr, mc_nick, f"%luckperms_in_group_{grp}%")
                if in_grp_raw is not None:
                    group_states[grp] = in_grp_raw.lower() in ("yes", "true", "да", "1")
    except Exception as e:
        print(f"[RCON Ошибка опроса игрока {mc_nick}] {e}", flush=True)

    return stats_result, group_states


def query_all_players_sync(links: dict, excluded_ids: set, m2d_groups: list[str]) -> tuple[dict, dict[str, dict[str, bool]]]:
    """
    Фоновый опрос ВСЕХ привязанных игроков в рамках ОДНОГО общего RCON-подключения.
    Выполняется в отдельном потоке (asyncio.to_thread), чтобы не блокировать команды бота.
    """
    cache = load_json(STATS_CACHE_FILE, {})
    all_group_states: dict[str, dict[str, bool]] = {}

    if not links:
        return cache, all_group_states

    try:
        with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
            for uid, mc_nick in links.items():
                try:
                    # 1. Статистика (если игрок не исключен из топа)
                    if uid not in excluded_ids:
                        user_stats = cache.get(uid, {
                            "nick": mc_nick,
                            "kills": 0,
                            "deaths": 0,
                            "seconds": 0,
                            "rank": "Игрок",
                        })
                        user_stats["nick"] = mc_nick

                        combo_placeholder = "%statistic_player_kills%|%statistic_deaths%|%statistic_seconds_played%|%luckperms_primary_group_name%"
                        raw_combo = parse_papi_with_mcr(mcr, mc_nick, combo_placeholder)
                        if raw_combo and "|" in raw_combo:
                            parts = raw_combo.split("|")
                            if len(parts) == 4:
                                if parts[0].isdigit():
                                    user_stats["kills"] = int(parts[0])
                                if parts[1].isdigit():
                                    user_stats["deaths"] = int(parts[1])
                                if parts[2].isdigit():
                                    user_stats["seconds"] = int(parts[2])
                                if parts[3] and not parts[3].startswith("%"):
                                    user_stats["rank"] = parts[3]
                        cache[uid] = user_stats

                    # 2. Проверка групп LuckPerms (Игра -> Discord)
                    if m2d_groups:
                        user_groups: dict[str, bool] = {}
                        for grp in m2d_groups:
                            in_grp_raw = parse_papi_with_mcr(mcr, mc_nick, f"%luckperms_in_group_{grp}%")
                            if in_grp_raw is not None:
                                user_groups[grp] = in_grp_raw.lower() in ("yes", "true", "да", "1")
                        all_group_states[uid] = user_groups
                except Exception as player_err:
                    print(f"[RCON Ошибка цикла для {mc_nick}] {player_err}", flush=True)
                    continue
    except Exception as conn_err:
        print(f"[RCON Ошибка фонового цикла] {conn_err}", flush=True)

    save_json(STATS_CACHE_FILE, cache)
    return cache, all_group_states


async def apply_discord_roles_from_states(member: discord.Member, group_states: dict[str, bool], m2d_map: dict):
    """Применяет изменения ролей в Discord на основе полученных статусов из LuckPerms."""
    if not group_states or not m2d_map:
        return

    roles_to_add = []
    roles_to_remove = []

    for lp_group, is_in_group in group_states.items():
        role_id_str = str(m2d_map.get(lp_group, ""))
        if not role_id_str.isdigit():
            continue
        role_obj = member.guild.get_role(int(role_id_str))
        if not role_obj:
            continue

        has_role = role_obj in member.roles
        if is_in_group and not has_role:
            roles_to_add.append(role_obj)
        elif not is_in_group and has_role:
            roles_to_remove.append(role_obj)

    try:
        if roles_to_add:
            await member.add_roles(*roles_to_add, reason="Синхронизация привилегий из Minecraft (LuckPerms)")
        if roles_to_remove:
            await member.remove_roles(*roles_to_remove, reason="Снятие привилегии в Minecraft (LuckPerms)")
    except discord.Forbidden:
        print(f"[Discord Ошибка] Нет прав на выдачу/снятие ролей у {member.display_name} (поднимите роль бота выше!).", flush=True)
    except Exception as e:
        print(f"[Discord Ошибка] При обновлении ролей {member.display_name}: {e}", flush=True)


async def fetch_and_sync_single_user(user_id: str, mc_nick: str, member: discord.Member | None = None) -> dict:
    """Асинхронно обновляет одного игрока (статистика + роли Игра -> Discord) за одно RCON-соединение."""
    cfg = get_config()
    m2d_map = cfg.get("mc_to_discord", {})
    m2d_groups = list(m2d_map.keys()) if member else []

    raw_stats, group_states = await asyncio.to_thread(
        query_single_player_sync, user_id, mc_nick, m2d_groups, True
    )

    cache = load_json(STATS_CACHE_FILE, {})
    user_stats = cache.get(user_id, {
        "nick": mc_nick,
        "kills": 0,
        "deaths": 0,
        "seconds": 0,
        "rank": "Игрок",
    })
    user_stats["nick"] = mc_nick

    if raw_stats:
        if raw_stats["kills"] is not None:
            user_stats["kills"] = raw_stats["kills"]
        if raw_stats["deaths"] is not None:
            user_stats["deaths"] = raw_stats["deaths"]
        if raw_stats["seconds"] is not None:
            user_stats["seconds"] = raw_stats["seconds"]
        if raw_stats["rank"] is not None:
            user_stats["rank"] = raw_stats["rank"]

    cache[user_id] = user_stats
    save_json(STATS_CACHE_FILE, cache)

    if member and group_states:
        await apply_discord_roles_from_states(member, group_states, m2d_map)

    return user_stats


async def cleanup_on_unlink(member: discord.Member | None, mc_nick: str):
    """При отвязке аккаунта снимает выданные обеими сторонами роли и группы."""
    cfg = get_config()
    cmds = [f"lp user {mc_nick} parent remove {lp_group}" for lp_group in set(cfg.get("discord_to_mc", {}).values())]
    if cmds:
        await asyncio.to_thread(run_rcon_batch, cmds)

    if member:
        roles_to_remove = []
        for role_id_str in cfg.get("mc_to_discord", {}).values():
            if str(role_id_str).isdigit():
                role_obj = member.guild.get_role(int(role_id_str))
                if role_obj and role_obj in member.roles:
                    roles_to_remove.append(role_obj)
        if roles_to_remove:
            try:
                await member.remove_roles(*roles_to_remove, reason="Отвязка аккаунта Minecraft")
            except Exception as e:
                print(f"[Discord Ошибка] Не удалось снять роли при отвязке: {e}", flush=True)


def format_seconds(seconds: int) -> str:
    """Переводит секунды в удобный формат (например, 14ч 25м)."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f"{hours}ч {minutes}м"
    return f"{minutes}м"


@tasks.loop(minutes=5)
async def background_sync_loop():
    """Фоновый цикл: опрашивает ВСЕХ игроков за ОДНО RCON-соединение в отдельном потоке."""
    cfg = get_config()
    excluded_ids = set(cfg.get("excluded_top", []))
    m2d_map = cfg.get("mc_to_discord", {})
    m2d_groups = list(m2d_map.keys())
    links = load_json(LINKS_FILE, {})

    if not links:
        return

    _, all_group_states = await asyncio.to_thread(
        query_all_players_sync, links, excluded_ids, m2d_groups
    )

    if all_group_states and m2d_map:
        for uid, group_states in all_group_states.items():
            if uid.isdigit():
                for guild in bot.guilds:
                    member = guild.get_member(int(uid))
                    if member:
                        await apply_discord_roles_from_states(member, group_states, m2d_map)


# ==================== СОБЫТИЯ БОТА ====================

@bot.event
async def on_ready():
    await bot.tree.sync()
    cfg = get_config()
    interval = max(1, int(cfg.get("sync_interval_minutes", 5)))
    background_sync_loop.change_interval(minutes=interval)
    if not background_sync_loop.is_running():
        background_sync_loop.start()
    print(f"Бот {bot.user} запущен! Пакетная RCON-оптимизация активна.", flush=True)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.roles == after.roles:
        return

    links = load_json(LINKS_FILE, {})
    mc_nick = links.get(str(after.id))
    if not mc_nick:
        return

    cfg = get_config()
    d2m = cfg.get("discord_to_mc", {})
    before_ids = {str(r.id) for r in before.roles}
    after_ids = {str(r.id) for r in after.roles}

    cmds = []
    for role_id_str, lp_group in d2m.items():
        if role_id_str not in before_ids and role_id_str in after_ids:
            cmds.append(f"lp user {mc_nick} parent add {lp_group}")
        elif role_id_str in before_ids and role_id_str not in after_ids:
            cmds.append(f"lp user {mc_nick} parent remove {lp_group}")

    if cmds:
        await asyncio.to_thread(run_rcon_batch, cmds)


@bot.event
async def on_command_error(ctx: commands.Context, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("🚫 У вас нет прав администратора для использования этой команды.", mention_author=False)
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply(
            f"❌ Не хватает аргументов! Введите `!хелп {ctx.command.name}`, чтобы посмотреть пример.",
            mention_author=False,
        )
    elif isinstance(error, commands.BadArgument):
        await ctx.reply(
            f"❌ Неверный формат аргумента! Проверьте подсказку: `!хелп {ctx.command.name}`.",
            mention_author=False,
        )
    elif isinstance(error, commands.CommandNotFound):
        return
    else:
        print(f"[Ошибка команды {ctx.command}] {error}", flush=True)


# ==================== КОМАНДА СПРАВКИ (!хелп / !help) ====================

@bot.command(name="хелп", aliases=["help", "помощь", "команды"])
async def custom_help(ctx: commands.Context, *, topic: str = None):
    """Интерактивная справка по всем командам и инструкция по привязке аккаунта."""
    topic_clean = topic.lower().lstrip("!/") if topic else None

    if topic_clean in ("привязка", "link", "verify", "unlink", "аккаунт", "гайд"):
        embed = discord.Embed(
            title="🔗 Как привязать аккаунт Minecraft и зачем это нужно",
            description=(
                "Привязка связывает ваш профиль **Discord** и игровой ник **Minecraft**.\n\n"
                "**Зачем это нужно:**\n"
                "• 🎖️ **Синхронизация ролей и доната:** привилегии с сервера автоматически выдаются в Discord, а специальные роли Discord (например, бустер) дают бонусы в игре.\n"
                "• 📊 **Личная статистика:** вы сможете смотреть свои убийства, смерти, K/D и наигранное время командой `!я`.\n"
                "• 🏆 **Участие в топах:** ваш прогресс попадает в общую таблицу лидеров `!топ`."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Шаг 1. Зайдите на сервер Minecraft",
            value="Вы должны находиться в сети на сервере, чтобы получить проверочный код в личный чат.",
            inline=False,
        )
        embed.add_field(
            name="Шаг 2. Запросите код в Discord (скрытая команда)",
            value="Введите слэш-команду (её видите только вы):\n`/link Ваш_Ник` *(пример: `/link Steve`)*",
            inline=False,
        )
        embed.add_field(
            name="Шаг 3. Подтвердите код",
            value=(
                "Посмотрите 6-значный код в чате игры и введите в Discord:\n"
                "`/verify 123456` *(скрытая команда, действует 5 минут)*.\n"
                "Чтобы отвязать аккаунт позже, используйте `/unlink`."
            ),
            inline=False,
        )
        embed.set_footer(text="Вернуться к общему списку команд: !хелп")
        await ctx.reply(embed=embed, mention_author=False)
        return

    command_details = {
        "я": (
            "👤 Команда `!я`",
            "Показывает вашу личную карточку игрока: игровой ранг, наигранное время, количество убийств, смертей, K/D и ваши роли в Discord.\n\n"
            "**Использование:** `!я`\n"
            "**Примечание:** По умолчанию чужую статистику смотреть нельзя (если админ не включил публичный режим).",
        ),
        "топ": (
            "🏆 Команда `!топ` (алиас: `!top`)",
            "Выводит топ-10 привязанных игроков сервера по выбранной категории.\n\n"
            "**Варианты использования:**\n"
            "• `!топ` или `!топ киллы` — по убийствам\n"
            "• `!топ смерти` — по количеству смертей\n"
            "• `!топ кд` — по соотношению K/D\n"
            "• `!топ время` — по наигранному времени",
        ),
        "top": (
            "🏆 Команда `!top` (она же `!топ`)",
            "Английский вариант команды `!топ`.\n\n"
            "**Варианты:** `!top kills`, `!top deaths`, `!top kd`, `!top time`",
        ),
        "настройки": (
            "⚙️ Админ-команда `!настройки` (алиас: `!config`)",
            "Управление гибридной синхронизацией ролей, исключениями из топа и параметрами бота.\n\n"
            "**Подкоманды:**\n"
            "• `!настройки` — показать текущие настройки\n"
            "• `!настройки из_игры <группа_LP> @Роль` — группа в MC выдает роль в Discord (главный — MC)\n"
            "• `!настройки убрать_из_игры <группа_LP>` — удалить связку Игра → Discord\n"
            "• `!настройки из_дс @Роль <группа_LP>` — роль Discord выдает группу в MC (главный — Discord)\n"
            "• `!настройки убрать_из_дс @Роль` — удалить связку Discord → Игра\n"
            "• `!настройки топ_исключить @Игрок` — скрыть/вернуть игрока в `!топ`\n"
            "• `!настройки интервал <минуты>` — частота фоновой проверки ролей и статистики\n"
            "• `!настройки чужая_стата <вкл/выкл>` — разрешить или запретить `!я @Игрок`",
        ),
    }

    if topic_clean in command_details:
        title, desc = command_details[topic_clean]
        embed = discord.Embed(title=title, description=desc, color=discord.Color.blurple())
        embed.set_footer(text="Привязка работает через '/', остальные команды через '!'")
        await ctx.reply(embed=embed, mention_author=False)
        return

    embed = discord.Embed(
        title="📖 Справка по командам бота",
        description=(
            "Привязка аккаунта работает через скрытые слэш-команды **`/`**, остальные команды — через **`!`**.\n"
            "Чтобы узнать подробности, напишите **`!хелп <команда>`**."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="🔗 Привязка аккаунта (пошаговый гайд)",
        value=(
            "• `!хелп привязка` — **подробная инструкция, как привязать ник и зачем это нужно**\n"
            "• `/link <Ник>` — запросить код подтверждения в игру *(видно только вам)*\n"
            "• `/verify <Код>` — подтвердить привязку кодом из игры *(видно только вам)*\n"
            "• `/unlink` — отвязать аккаунт Minecraft *(видно только вам)*"
        ),
        inline=False,
    )
    embed.add_field(
        name="📊 Статистика и рейтинги",
        value=(
            "• `!я` — ваша личная статистика, ранг и роли\n"
            "• `!топ [киллы | смерти | кд | время]` — таблица лидеров сервера"
        ),
        inline=False,
    )
    if isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator:
        embed.add_field(
            name="🛠️ Для администраторов",
            value=(
                "• `!настройки` (или `!config`) — управление гибридными связками ролей и параметрами бота\n"
                "• `!хелп настройки` — подробный список всех админ-команд"
            ),
            inline=False,
        )
    embed.set_footer(text="Пример подробной справки: !хелп топ  •  !хелп привязка")
    await ctx.reply(embed=embed, mention_author=False)


# ==================== СКРЫТАЯ ПРИВЯЗКА ТОЛЬКО ЧЕРЕЗ СЛЭШ (/link, /verify, /unlink) ====================

@bot.tree.command(name="link", description="Шаг 1: Запросить код подтверждения в игру (видно только вам)")
@app_commands.describe(nickname="Ваш точный ник на сервере Minecraft (вы должны быть в сети)")
async def slash_link_account(interaction: discord.Interaction, nickname: str):
    await interaction.response.defer(ephemeral=True)

    if not nickname.replace("_", "").isalnum() or not (3 <= len(nickname) <= 16):
        await interaction.followup.send(
            "❌ Некорректный ник. Используйте только латинские буквы, цифры и `_` (от 3 до 16 символов).",
            ephemeral=True,
        )
        return

    links = load_json(LINKS_FILE, {})
    user_id = str(interaction.user.id)

    for uid, saved_nick in links.items():
        if saved_nick.lower() == nickname.lower() and uid != user_id:
            await interaction.followup.send(
                "❌ Этот ник уже привязан к другому аккаунту Discord!",
                ephemeral=True,
            )
            return

    code = str(random.randint(100000, 999999))
    is_sent, raw_resp = await asyncio.to_thread(send_mc_code, nickname, code)

    if not is_sent:
        await interaction.followup.send(
            f"❌ Игрок **`{nickname}`** сейчас не в сети (или RCON недоступен)!\n"
            f"Зайдите на сервер Minecraft и повторите команду `/link {nickname}`.\n"
            f"*(Ответ сервера: `{raw_resp or 'пусто'}`)*",
            ephemeral=True,
        )
        return

    pending_links[user_id] = {
        "nick": nickname,
        "code": code,
        "expires": time.time() + 300,
    }

    await interaction.followup.send(
        f"📩 Код подтверждения отправлен вам в личный чат на сервере (**`{nickname}`**).\n"
        f"Чтобы завершить привязку, введите команду `/verify {code}` (действует 5 минут).",
        ephemeral=True,
    )


@bot.tree.command(name="verify", description="Шаг 2: Ввести код из чата Minecraft (видно только вам)")
@app_commands.describe(code="6-значный код, который пришел вам в игре")
async def slash_verify_account(interaction: discord.Interaction, code: str):
    await interaction.response.defer(ephemeral=True)

    user_id = str(interaction.user.id)
    pending = pending_links.get(user_id)

    if not pending:
        await interaction.followup.send(
            "❌ Вы не запрашивали код. Сначала используйте команду `/link Ваш_Ник` (подробнее: `!хелп привязка`).",
            ephemeral=True,
        )
        return

    if time.time() > pending["expires"]:
        del pending_links[user_id]
        await interaction.followup.send(
            "⌛ Время действия кода истекло (5 минут). Запросите новый через `/link`.",
            ephemeral=True,
        )
        return

    if code.strip() != pending["code"]:
        await interaction.followup.send(
            "❌ Неверный код! Проверьте сообщение в чате Minecraft.",
            ephemeral=True,
        )
        return

    nickname = pending["nick"]
    del pending_links[user_id]

    links = load_json(LINKS_FILE, {})
    links[user_id] = nickname
    save_json(LINKS_FILE, links)

    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if member:
        await asyncio.to_thread(sync_discord_to_mc, member, nickname)
    await fetch_and_sync_single_user(user_id, nickname, member)

    await interaction.followup.send(
        f"✅ Аккаунт **`{nickname}`** успешно подтвержден и привязан! Ваши роли и привилегии синхронизированы.",
        ephemeral=True,
    )


@bot.tree.command(name="unlink", description="Отвязать аккаунт Minecraft от вашего Discord (видно только вам)")
async def slash_unlink_account(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    links = load_json(LINKS_FILE, {})
    user_id = str(interaction.user.id)
    mc_nick = links.pop(user_id, None)

    if not mc_nick:
        await interaction.followup.send(
            "❌ К вашему Discord не привязан ни один аккаунт Minecraft.",
            ephemeral=True,
        )
        return

    save_json(LINKS_FILE, links)
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    await cleanup_on_unlink(member, mc_nick)

    cache = load_json(STATS_CACHE_FILE, {})
    if user_id in cache:
        del cache[user_id]
        save_json(STATS_CACHE_FILE, cache)

    await interaction.followup.send(
        f"🔓 Ник **`{mc_nick}`** отвязан от вашего аккаунта. Синхронизируемые роли и группы сняты.",
        ephemeral=True,
    )


# ==================== СТАТИСТИКА (!я, скрытый алиас !z) И ТОП (!топ / !top) ====================

@bot.command(name="я", aliases=["Я", "z", "Z", "me"])
async def my_profile(ctx: commands.Context, member: discord.Member = None):
    """Показывает личную статистику игрока."""
    cfg = get_config()
    allow_public = cfg.get("allow_public_stats", False)

    if member and member != ctx.author and not allow_public:
        await ctx.reply(
            "🔒 Просмотр чужой статистики отключен. Чтобы посмотреть свою, просто напишите `!я`.",
            mention_author=False,
        )
        return

    target = member if (member and allow_public) else ctx.author
    user_id = str(target.id)
    links = load_json(LINKS_FILE, {})
    mc_nick = links.get(user_id)

    if not mc_nick:
        msg = (
            "❌ Ваш аккаунт еще не привязан! Напишите `!хелп привязка`, чтобы узнать, как это сделать."
            if target == ctx.author
            else f"❌ Пользователь {target.display_name} еще не привязал свой аккаунт Minecraft."
        )
        await ctx.reply(msg, mention_author=False)
        return

    async with ctx.typing():
        target_member = target if isinstance(target, discord.Member) else None
        stats = await fetch_and_sync_single_user(user_id, mc_nick, target_member)

        kills = stats["kills"]
        deaths = stats["deaths"]
        kd = round(kills / deaths, 2) if deaths > 0 else float(kills)
        playtime_str = format_seconds(stats["seconds"])
        mc_rank = stats["rank"]

        discord_roles = [
            role.mention for role in reversed(target.roles) if not role.is_default()
        ]
        roles_text = ", ".join(discord_roles) if discord_roles else "Нет ролей"

        embed = discord.Embed(
            title=f"👤 Статистика игрока: {mc_nick}",
            color=target.color if target.color.value != 0 else discord.Color.blurple(),
        )
        embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{mc_nick}/128")

        embed.add_field(name="🎖️ Ранг на сервере", value=f"`{mc_rank.upper()}`", inline=True)
        embed.add_field(name="⏳ Наиграно времени", value=f"**{playtime_str}**", inline=True)
        embed.add_field(
            name="⚔️ Боевая статистика",
            value=f"Убийств: **{kills}** • Смертей: **{deaths}** • K/D: **{kd}**",
            inline=False,
        )
        embed.add_field(name="🎭 Роли в Discord", value=roles_text, inline=False)
        embed.set_footer(text="Справка по командам: !хелп")

    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="топ", aliases=["top", "лидеры"])
async def leaderboard(ctx: commands.Context, category: str = "киллы"):
    """Таблица лидеров сервера (!топ [киллы | смерти | кд | время])."""
    cat = category.lower()
    cat_map = {
        "киллы": "kills",
        "убийства": "kills",
        "kills": "kills",
        "смерти": "deaths",
        "deaths": "deaths",
        "кд": "kd",
        "kd": "kd",
        "время": "time",
        "онлайн": "time",
        "time": "time",
    }
    norm_cat = cat_map.get(cat)
    if not norm_cat:
        await ctx.reply(
            "❌ Неизвестная категория топа! Доступно: `киллы`, `смерти`, `кд`, `время`.\n"
            "Пример: `!топ время`",
            mention_author=False,
        )
        return

    cfg = get_config()
    excluded_ids = set(cfg.get("excluded_top", []))
    links = load_json(LINKS_FILE, {})
    cache = load_json(STATS_CACHE_FILE, {})

    players_data = []
    for uid, mc_nick in links.items():
        if uid in excluded_ids:
            continue
        stats = cache.get(uid) or await fetch_and_sync_single_user(uid, mc_nick, None)
        kills = stats["kills"]
        deaths = stats["deaths"]
        kd = round(kills / deaths, 2) if deaths > 0 else float(kills)
        players_data.append({
            "uid": uid,
            "nick": mc_nick,
            "kills": kills,
            "deaths": deaths,
            "kd": kd,
            "seconds": stats["seconds"],
        })

    if not players_data:
        await ctx.reply("📉 Пока нет данных для отображения топа.", mention_author=False)
        return

    titles = {
        "kills": ("⚔️ Топ игроков по убийствам", lambda x: x["kills"], lambda x: f"**{x['kills']}** убийств"),
        "deaths": ("💀 Топ игроков по смертям", lambda x: x["deaths"], lambda x: f"**{x['deaths']}** смертей"),
        "kd": ("🎯 Топ игроков по K/D", lambda x: x["kd"], lambda x: f"**{x['kd']}** K/D ({x['kills']}/{x['deaths']})"),
        "time": ("⏳ Топ игроков по наигранному времени", lambda x: x["seconds"], lambda x: f"**{format_seconds(x['seconds'])}**"),
    }

    title, sort_key, value_formatter = titles[norm_cat]
    players_data.sort(key=sort_key, reverse=True)
    top_10 = players_data[:10]

    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for idx, p in enumerate(top_10):
        prefix = medals[idx] if idx < 3 else f"**{idx + 1}.**"
        lines.append(f"{prefix} `{p['nick']}` — {value_formatter(p)}")

    embed = discord.Embed(
        title=title,
        description="\n".join(lines),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="Категории: !топ киллы | !топ смерти | !топ кд | !топ время")
    await ctx.reply(embed=embed, mention_author=False)


# ==================== АДМИН-НАСТРОЙКИ (!настройки / !config) ====================

@bot.group(name="настройки", aliases=["config", "settings"], invoke_without_command=True)
@commands.has_permissions(administrator=True)
async def admin_settings(ctx: commands.Context):
    """Показывает текущие настройки гибридной синхронизации и бота."""
    cfg = get_config()
    m2d = cfg.get("mc_to_discord", {})
    d2m = cfg.get("discord_to_mc", {})
    excluded = cfg.get("excluded_top", [])
    interval = cfg.get("sync_interval_minutes", 5)
    public_stats = "Включен" if cfg.get("allow_public_stats", False) else "Выключен"

    m2d_lines = []
    for grp, rid in m2d.items():
        role_obj = ctx.guild.get_role(int(rid)) if ctx.guild and str(rid).isdigit() else None
        role_display = role_obj.mention if role_obj else f"`ID:{rid}`"
        m2d_lines.append(f"• Группа `{grp}` → {role_display}")
    m2d_str = "\n".join(m2d_lines) if m2d_lines else "Не настроены"

    d2m_lines = []
    for rid, grp in d2m.items():
        role_obj = ctx.guild.get_role(int(rid)) if ctx.guild and str(rid).isdigit() else None
        role_display = role_obj.mention if role_obj else f"`ID:{rid}`"
        d2m_lines.append(f"• {role_display} → группа `{grp}`")
    d2m_str = "\n".join(d2m_lines) if d2m_lines else "Не настроены"

    excl_lines = [f"<@{uid}>" for uid in excluded]
    excl_str = ", ".join(excl_lines) if excl_lines else "Никто не исключен"

    embed = discord.Embed(
        title="⚙️ Настройки гибридного бота",
        color=discord.Color.orange(),
    )
    embed.add_field(name="🎮 Игра → Discord (Донат, главный — MC)", value=m2d_str, inline=False)
    embed.add_field(name="💬 Discord → Игра (Бустеры/Роли, главный — DS)", value=d2m_str, inline=False)
    embed.add_field(name="🚫 Исключены из !топ", value=excl_str, inline=False)
    embed.add_field(name="⏱️ Интервал фоновой проверки", value=f"Каждые **{interval}** мин.", inline=True)
    embed.add_field(name="👁️ Просмотр чужой статистики", value=f"**{public_stats}**", inline=True)
    embed.set_footer(text="Подсказка по изменению параметров: !хелп настройки")

    await ctx.reply(embed=embed, mention_author=False)


@admin_settings.command(name="из_игры", aliases=["from_mc", "mc2ds"])
@commands.has_permissions(administrator=True)
async def set_mc_to_ds(ctx: commands.Context, lp_group: str, role: discord.Role):
    """Группа LuckPerms выдает роль в Discord: !настройки из_игры vip @VIP"""
    grp = lp_group.strip().lower()
    cfg = get_config()
    if str(role.id) in cfg.get("discord_to_mc", {}):
        await ctx.reply(
            f"⚠️ Роль {role.mention} уже привязана в обратную сторону (`Discord → Игра`). Удалите её оттуда во избежание конфликта!",
            mention_author=False,
        )
        return
    cfg["mc_to_discord"][grp] = str(role.id)
    save_config(cfg)
    await ctx.reply(
        f"✅ Сохранено (Игра → Discord): группа **`{grp}`** в LuckPerms теперь выдает роль {role.mention}.",
        mention_author=False,
    )


@admin_settings.command(name="убрать_из_игры", aliases=["del_mc", "remove_mc"])
@commands.has_permissions(administrator=True)
async def remove_mc_to_ds(ctx: commands.Context, lp_group: str):
    """Удалить связку Игра -> Discord: !настройки убрать_из_игры vip"""
    grp = lp_group.strip().lower()
    cfg = get_config()
    if grp in cfg.get("mc_to_discord", {}):
        del cfg["mc_to_discord"][grp]
        save_config(cfg)
        await ctx.reply(f"🗑️ Связка `Игра → Discord` для группы **`{grp}`** удалена.", mention_author=False)
    else:
        await ctx.reply(f"❌ Группа **`{grp}`** не найдена в списке `Игра → Discord`.", mention_author=False)


@admin_settings.command(name="из_дс", aliases=["from_ds", "ds2mc", "роль"])
@commands.has_permissions(administrator=True)
async def set_ds_to_mc(ctx: commands.Context, role: discord.Role, lp_group: str):
    """Роль Discord выдает группу в LuckPerms: !настройки из_дс @Бустер booster"""
    grp = lp_group.strip().lower()
    cfg = get_config()
    if grp in cfg.get("mc_to_discord", {}):
        await ctx.reply(
            f"⚠️ Группа **`{grp}`** уже привязана в обратную сторону (`Игра → Discord`). Удалите её оттуда во избежание конфликта!",
            mention_author=False,
        )
        return
    cfg["discord_to_mc"][str(role.id)] = grp
    save_config(cfg)
    await ctx.reply(
        f"✅ Сохранено (Discord → Игра): роль {role.mention} теперь выдает группу **`{grp}`** в LuckPerms.",
        mention_author=False,
    )


@admin_settings.command(name="убрать_из_дс", aliases=["del_ds", "remove_ds", "убрать_роль"])
@commands.has_permissions(administrator=True)
async def remove_ds_to_mc(ctx: commands.Context, role: discord.Role):
    """Удалить связку Discord -> Игра: !настройки убрать_из_дс @Бустер"""
    cfg = get_config()
    if str(role.id) in cfg.get("discord_to_mc", {}):
        del cfg["discord_to_mc"][str(role.id)]
        save_config(cfg)
        await ctx.reply(f"🗑️ Связка `Discord → Игра` для роли {role.mention} удалена.", mention_author=False)
    else:
        await ctx.reply(f"❌ Роль {role.mention} не найдена в списке `Discord → Игра`.", mention_author=False)


@admin_settings.command(name="топ_исключить", aliases=["exclude", "top_exclude"])
@commands.has_permissions(administrator=True)
async def toggle_top_exclude(ctx: commands.Context, member: discord.Member):
    """Исключить или вернуть игрока в !топ: !настройки топ_исключить @Админ"""
    cfg = get_config()
    uid = str(member.id)
    if uid in cfg["excluded_top"]:
        cfg["excluded_top"].remove(uid)
        save_config(cfg)
        await ctx.reply(f"✅ Пользователь {member.mention} **возвращен** в таблицу лидеров `!топ`.", mention_author=False)
    else:
        cfg["excluded_top"].append(uid)
        save_config(cfg)
        await ctx.reply(f"🚫 Пользователь {member.mention} **исключен** из таблицы лидеров `!топ`.", mention_author=False)


@admin_settings.command(name="интервал", aliases=["interval"])
@commands.has_permissions(administrator=True)
async def set_sync_interval(ctx: commands.Context, minutes: int):
    """Изменить интервал фоновой проверки ролей и статистики (в минутах): !настройки интервал 5"""
    if minutes < 1 or minutes > 1440:
        await ctx.reply("❌ Укажите число от `1` до `1440` минут.", mention_author=False)
        return
    cfg = get_config()
    cfg["sync_interval_minutes"] = minutes
    save_config(cfg)
    background_sync_loop.change_interval(minutes=minutes)
    await ctx.reply(f"✅ Интервал фоновой синхронизации изменен на **{minutes} мин.**", mention_author=False)


@admin_settings.command(name="чужая_стата", aliases=["public_stats"])
@commands.has_permissions(administrator=True)
async def toggle_public_stats(ctx: commands.Context, mode: str):
    """Разрешить или запретить смотреть чужую статистику: !настройки чужая_стата вкл/выкл"""
    val = mode.lower()
    if val in ("вкл", "on", "true", "да", "1"):
        state = True
    elif val in ("выкл", "off", "false", "нет", "0"):
        state = False
    else:
        await ctx.reply("❌ Укажите `вкл` или `выкл` (пример: `!настройки чужая_стата выкл`).", mention_author=False)
        return

    cfg = get_config()
    cfg["allow_public_stats"] = state
    save_config(cfg)
    status_text = "разрешен" if state else "запрещен"
    await ctx.reply(f"✅ Просмотр чужой статистики теперь **{status_text}**.", mention_author=False)


if __name__ == "__main__":
    bot.run(TOKEN)
