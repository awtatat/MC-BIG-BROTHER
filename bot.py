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

# Стандартные настройки (меняются прямо из Discord через !настройки / !config)
DEFAULT_CONFIG = {
    "role_to_group": {
        "111111111111111111": "vip",
        "222222222222222222": "premium",
    },
    "excluded_top": [],
    "sync_interval_minutes": 10,
    "allow_public_stats": False,
}

# Временное хранилище кодов подтверждения: { "discord_id": {"nick": ..., "code": ..., "expires": ...} }
pending_links = {}

intents = discord.Intents.default()
intents.members = True          # Для отслеживания изменений ролей
intents.message_content = True  # Для чтения команд на "!"

# help_command=None отключает встроенный англоязычный !help, чтобы работал наш кастомный !хелп / !help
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
    return merged


def save_config(cfg: dict):
    save_json(CONFIG_FILE, cfg)


# ==================== RCON И СИНХРОНИЗАЦИЯ РОЛЕЙ ====================

def send_rcon(command: str):
    """Отправляет команду в консоль сервера Minecraft через RCON."""
    try:
        with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
            resp = mcr.command(command)
            print(f"[RCON] {command} -> {resp}", flush=True)
    except Exception as e:
        print(f"[RCON Ошибка] Не удалось выполнить '{command}': {e}", flush=True)


def send_mc_code(nickname: str, code: str) -> bool:
    """Отправляет игроку личный код подтверждения в чат игры через /tellraw."""
    tellraw_json = json.dumps(
        [
            {"text": "\n[Discord] ", "color": "blue", "bold": True},
            {"text": "Ваш код подтверждения: ", "color": "white"},
            {"text": code, "color": "green", "bold": True},
            {"text": "\nВведите в Discord: ", "color": "gray"},
            {"text": f"/verify {code}", "color": "yellow"},
            {"text": " или ", "color": "gray"},
            {"text": f"!verify {code}", "color": "yellow"},
            {"text": " (действует 5 мин).\n", "color": "gray"},
        ],
        ensure_ascii=False,
    )
    try:
        with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
            resp = mcr.command(f"tellraw {nickname} {tellraw_json}")
            if "No player was found" in resp or "не найден" in resp.lower():
                return False
            return True
    except Exception as e:
        print(f"[RCON Ошибка] Не удалось отправить код игроку {nickname}: {e}", flush=True)
        return False


def sync_member_roles(member: discord.Member, mc_nick: str):
    """Синхронизирует все роли участника с группами LuckPerms."""
    cfg = get_config()
    role_map = cfg.get("role_to_group", {})
    member_role_ids = {str(role.id) for role in member.roles}
    for role_id_str, lp_group in role_map.items():
        if role_id_str in member_role_ids:
            send_rcon(f"lp user {mc_nick} parent add {lp_group}")
        else:
            send_rcon(f"lp user {mc_nick} parent remove {lp_group}")


def remove_all_groups(mc_nick: str):
    """Снимает все синхронизируемые группы при отвязке аккаунта."""
    cfg = get_config()
    role_map = cfg.get("role_to_group", {})
    for lp_group in set(role_map.values()):
        send_rcon(f"lp user {mc_nick} parent remove {lp_group}")


# ==================== СБОР И КЭШИРОВАНИЕ СТАТИСТИКИ ====================

def get_papi_value(nickname: str, placeholder: str) -> str | None:
    """Запрашивает плейсхолдер через RCON (/papi parse)."""
    try:
        with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
            resp = mcr.command(f"papi parse {nickname} {placeholder}")
            clean_resp = re.sub(r"§[0-9a-fk-or]", "", resp).strip()
            if not clean_resp or clean_resp.startswith("%") or "not found" in clean_resp.lower():
                return None
            return clean_resp
    except Exception as e:
        print(f"[RCON Ошибка PAPI] {placeholder} для {nickname}: {e}", flush=True)
        return None


def format_seconds(seconds: int) -> str:
    """Переводит секунды в удобный формат (например, 14ч 25м)."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f"{hours}ч {minutes}м"
    return f"{minutes}м"


def fetch_and_cache_stats(user_id: str, mc_nick: str) -> dict:
    """Получает свежую статистику по RCON и обновляет локальный кэш для оффлайн-режима."""
    cache = load_json(STATS_CACHE_FILE, {})
    user_stats = cache.get(user_id, {
        "nick": mc_nick,
        "kills": 0,
        "deaths": 0,
        "seconds": 0,
        "rank": "Игрок",
    })
    user_stats["nick"] = mc_nick

    kills_raw = get_papi_value(mc_nick, "%statistic_player_kills%")
    deaths_raw = get_papi_value(mc_nick, "%statistic_deaths%")
    seconds_raw = get_papi_value(mc_nick, "%statistic_seconds_played%")
    rank_raw = get_papi_value(mc_nick, "%luckperms_primary_group_name%")

    if kills_raw and kills_raw.isdigit():
        user_stats["kills"] = int(kills_raw)
    if deaths_raw and deaths_raw.isdigit():
        user_stats["deaths"] = int(deaths_raw)
    if seconds_raw and seconds_raw.isdigit():
        user_stats["seconds"] = int(seconds_raw)
    if rank_raw:
        user_stats["rank"] = rank_raw

    cache[user_id] = user_stats
    save_json(STATS_CACHE_FILE, cache)
    return user_stats


@tasks.loop(minutes=10)
async def background_stats_sync():
    """Периодически обновляет статистику всех привязанных игроков в фоне."""
    cfg = get_config()
    excluded_ids = set(cfg.get("excluded_top", []))
    links = load_json(LINKS_FILE, {})
    for uid, mc_nick in links.items():
        if uid not in excluded_ids:
            fetch_and_cache_stats(uid, mc_nick)


# ==================== СОБЫТИЯ БОТА ====================

@bot.event
async def on_ready():
    await bot.tree.sync()
    cfg = get_config()
    interval = max(1, int(cfg.get("sync_interval_minutes", 10)))
    background_stats_sync.change_interval(minutes=interval)
    if not background_stats_sync.is_running():
        background_stats_sync.start()
    print(f"Бот {bot.user} запущен! Привязка на '/', остальные команды на '!'", flush=True)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.roles == after.roles:
        return

    links = load_json(LINKS_FILE, {})
    mc_nick = links.get(str(after.id))
    if not mc_nick:
        return

    cfg = get_config()
    role_map = cfg.get("role_to_group", {})
    before_ids = {str(r.id) for r in before.roles}
    after_ids = {str(r.id) for r in after.roles}

    for role_id_str, lp_group in role_map.items():
        if role_id_str not in before_ids and role_id_str in after_ids:
            send_rcon(f"lp user {mc_nick} parent add {lp_group}")
        elif role_id_str in before_ids and role_id_str not in after_ids:
            send_rcon(f"lp user {mc_nick} parent remove {lp_group}")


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

    if topic_clean in ("привязка", "link", "verify", "аккаунт", "гайд"):
        embed = discord.Embed(
            title="🔗 Как привязать аккаунт Minecraft и зачем это нужно",
            description=(
                "Привязка связывает ваш профиль **Discord** и игровой ник **Minecraft**.\n\n"
                "**Зачем это нужно:**\n"
                "• 🎖️ **Автовыдача привилегий:** роли из Discord (например, VIP, бустер или донат-роли) автоматически выдаются вам на сервере.\n"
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
                "`/verify 123456` *(скрыто)* или `!verify 123456`\n"
                "*(Код действует 5 минут. Чтобы отвязать аккаунт позже, используйте `!unlink`)*."
            ),
            inline=False,
        )
        embed.set_footer(text="Вернуться к общему списку команд: !хелп")
        await ctx.reply(embed=embed, mention_author=False)
        return

    command_details = {
        "я": (
            "👤 Команда `!я` (алиасы: `!z`, `!me`)",
            "Показывает вашу личную карточку игрока: игровой ранг, наигранное время, количество убийств, смертей, K/D и ваши роли в Discord.\n\n"
            "**Использование:** `!я`\n"
            "**Примечание:** По умолчанию чужую статистику смотреть нельзя (если админ не включил публичный режим).",
        ),
        "z": (
            "👤 Команда `!z` (она же `!я`)",
            "Быстрый псевдоним команды `!я` для просмотра вашей личной статистики.\n\n**Использование:** `!z`",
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
        "unlink": (
            "🔓 Команда `!unlink` (алиас: `!отвязать`)",
            "Отвязывает ваш ник Minecraft от аккаунта Discord. При этом синхронизируемые привилегии на сервере снимаются, а профиль убирается из топа.\n\n"
            "**Использование:** `!unlink`",
        ),
        "настройки": (
            "⚙️ Админ-команда `!настройки` (алиас: `!config`)",
            "Позволяет администраторам прямо из чата настраивать связки ролей, исключения из топа и параметры бота.\n\n"
            "**Подкоманды:**\n"
            "• `!настройки` — показать текущие настройки\n"
            "• `!настройки роль @Роль группа` — связать роль Discord с группой LuckPerms\n"
            "• `!настройки убрать_роль @Роль` — удалить связку роли\n"
            "• `!настройки топ_исключить @Игрок` — скрыть/вернуть игрока в `!топ`\n"
            "• `!настройки интервал <минуты>` — частота фонового обновления статистики\n"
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
            "• `/verify <Код>` (или `!verify <Код>`) — подтвердить привязку кодом из игры\n"
            "• `!unlink` — отвязать аккаунт Minecraft"
        ),
        inline=False,
    )
    embed.add_field(
        name="📊 Статистика и рейтинги",
        value=(
            "• `!я` / `!z` — ваша личная статистика, ранг и роли\n"
            "• `!топ [киллы | смерти | кд | время]` — таблица лидеров сервера"
        ),
        inline=False,
    )
    if isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator:
        embed.add_field(
            name="🛠️ Для администраторов",
            value=(
                "• `!настройки` (или `!config`) — управление связками ролей, исключениями из топа и параметрами бота\n"
                "• `!хелп настройки` — подробный список всех админ-команд"
            ),
            inline=False,
        )
    embed.set_footer(text="Пример подробной справки: !хелп топ  •  !хелп привязка")
    await ctx.reply(embed=embed, mention_author=False)


# ==================== СКРЫТАЯ ПРИВЯЗКА ЧЕРЕЗ СЛЭШ (/link и /verify) ====================

def process_verify_logic(user: discord.User | discord.Member, code: str) -> tuple[bool, str]:
    """Общая логика проверки кода для /verify и !verify."""
    user_id = str(user.id)
    pending = pending_links.get(user_id)

    if not pending:
        return False, "❌ Вы не запрашивали код. Сначала используйте команду `/link Ваш_Ник` (подробнее: `!хелп привязка`)."

    if time.time() > pending["expires"]:
        del pending_links[user_id]
        return False, "⌛ Время действия кода истекло (5 минут). Запросите новый через `/link`."

    if code.strip() != pending["code"]:
        return False, "❌ Неверный код! Проверьте сообщение в чате Minecraft."

    nickname = pending["nick"]
    del pending_links[user_id]

    links = load_json(LINKS_FILE, {})
    links[user_id] = nickname
    save_json(LINKS_FILE, links)

    if isinstance(user, discord.Member):
        sync_member_roles(user, nickname)
    fetch_and_cache_stats(user_id, nickname)

    return True, f"✅ Аккаунт **`{nickname}`** успешно подтвержден и привязан! Ваши роли синхронизированы."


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
    is_sent = send_mc_code(nickname, code)

    if not is_sent:
        await interaction.followup.send(
            f"❌ Игрок **`{nickname}`** сейчас не в сети (или RCON недоступен)!\n"
            f"Зайдите на сервер Minecraft и повторите команду `/link {nickname}`.",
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
        f"Чтобы завершить привязку, введите `/verify <код>` или `!verify <код>` (действует 5 минут).",
        ephemeral=True,
    )


@bot.tree.command(name="verify", description="Шаг 2: Ввести код из чата Minecraft (видно только вам)")
@app_commands.describe(code="6-значный код, который пришел вам в игре")
async def slash_verify_account(interaction: discord.Interaction, code: str):
    await interaction.response.defer(ephemeral=True)
    _, msg = process_verify_logic(interaction.user, code)
    await interaction.followup.send(msg, ephemeral=True)


@bot.command(name="verify", aliases=["код", "подтвердить"])
async def prefix_verify_account(ctx: commands.Context, code: str):
    """Текстовый дубль подтверждения кода (!verify <код>) на случай, если игрок ввел его через '!'."""
    async with ctx.typing():
        _, msg = process_verify_logic(ctx.author, code)
    await ctx.reply(msg, mention_author=False)


@bot.command(name="unlink", aliases=["отвязать"])
async def unlink_account(ctx: commands.Context):
    """Отвязать аккаунт Minecraft от вашего Discord."""
    links = load_json(LINKS_FILE, {})
    user_id = str(ctx.author.id)
    mc_nick = links.pop(user_id, None)

    if not mc_nick:
        await ctx.reply(
            "❌ К вашему Discord не привязан ни один аккаунт Minecraft.",
            mention_author=False,
        )
        return

    save_json(LINKS_FILE, links)
    async with ctx.typing():
        remove_all_groups(mc_nick)

    cache = load_json(STATS_CACHE_FILE, {})
    if user_id in cache:
        del cache[user_id]
        save_json(STATS_CACHE_FILE, cache)

    await ctx.reply(
        f"🔓 Ник **`{mc_nick}`** отвязан от вашего аккаунта. Синхронизируемые роли на сервере сняты.",
        mention_author=False,
    )


# ==================== СТАТИСТИКА (!я / !z) И ТОП (!топ / !top) ====================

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
        stats = fetch_and_cache_stats(user_id, mc_nick)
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
        stats = cache.get(uid) or fetch_and_cache_stats(uid, mc_nick)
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
    """Показывает текущие настройки бота (только для администраторов)."""
    cfg = get_config()
    role_map = cfg.get("role_to_group", {})
    excluded = cfg.get("excluded_top", [])
    interval = cfg.get("sync_interval_minutes", 10)
    public_stats = "Включен" if cfg.get("allow_public_stats", False) else "Выключен"

    role_lines = []
    for rid, grp in role_map.items():
        role_obj = ctx.guild.get_role(int(rid)) if ctx.guild and rid.isdigit() else None
        role_display = role_obj.mention if role_obj else f"`ID:{rid}`"
        role_lines.append(f"• {role_display} → группа `{grp}`")
    roles_str = "\n".join(role_lines) if role_lines else "Не настроены"

    excl_lines = [f"<@{uid}>" for uid in excluded]
    excl_str = ", ".join(excl_lines) if excl_lines else "Никто не исключен"

    embed = discord.Embed(
        title="⚙️ Текущие настройки бота",
        color=discord.Color.orange(),
    )
    embed.add_field(name="🎭 Связки ролей (Discord → LuckPerms)", value=roles_str, inline=False)
    embed.add_field(name="🚫 Исключены из !топ", value=excl_str, inline=False)
    embed.add_field(name="⏱️ Интервал обновления топа", value=f"Каждые **{interval}** мин.", inline=True)
    embed.add_field(name="👁️ Просмотр чужой статистики", value=f"**{public_stats}**", inline=True)
    embed.set_footer(text="Подсказка по изменению параметров: !хелп настройки")

    await ctx.reply(embed=embed, mention_author=False)


@admin_settings.command(name="роль", aliases=["role"])
@commands.has_permissions(administrator=True)
async def set_role_link(ctx: commands.Context, role: discord.Role, lp_group: str):
    """Связать роль Discord с группой LuckPerms: !настройки роль @VIP vip"""
    cfg = get_config()
    cfg["role_to_group"][str(role.id)] = lp_group.strip()
    save_config(cfg)
    await ctx.reply(
        f"✅ Связка сохранена: роль {role.mention} теперь выдает группу **`{lp_group.strip()}`** в LuckPerms.",
        mention_author=False,
    )


@admin_settings.command(name="убрать_роль", aliases=["delrole", "remove_role"])
@commands.has_permissions(administrator=True)
async def remove_role_link(ctx: commands.Context, role: discord.Role):
    """Удалить связку роли: !настройки убрать_роль @VIP"""
    cfg = get_config()
    if str(role.id) in cfg["role_to_group"]:
        del cfg["role_to_group"][str(role.id)]
        save_config(cfg)
        await ctx.reply(f"🗑️ Связка для роли {role.mention} удалена.", mention_author=False)
    else:
        await ctx.reply(f"❌ Роль {role.mention} не найдена в списке связок.", mention_author=False)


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
    """Изменить интервал фонового обновления статистики (в минутах): !настройки интервал 15"""
    if minutes < 1 or minutes > 1440:
        await ctx.reply("❌ Укажите число от `1` до `1440` минут.", mention_author=False)
        return
    cfg = get_config()
    cfg["sync_interval_minutes"] = minutes
    save_config(cfg)
    background_stats_sync.change_interval(minutes=minutes)
    await ctx.reply(f"✅ Интервал обновления статистики изменен на **{minutes} мин.**", mention_author=False)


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
