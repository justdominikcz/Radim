import os
import asyncio
import logging
import discord
from discord.ext import commands, tasks
from aiohttp import web

TOKEN = (os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
INTERVAL = max(60, int(os.getenv("SCAN_INTERVAL_SECONDS", "180")))
PORT = int(os.getenv("PORT", "10000"))
PUBLISH_API_TOKEN = os.getenv("PUBLISH_API_TOKEN", "").strip()
DELAY = max(0.5, float(os.getenv("REQUEST_DELAY_SECONDS", "1.0")))
CHANNEL_DELAY = max(1.0, float(os.getenv("CHANNEL_DELAY_SECONDS", "1.2")))
PUBLISH_PANEL_CHANNEL_ID = 1586384635536081078
EDITOR_ROLE_IDS = {
    1414009969694478499,
    1413838785816432692,
    1413854573256511590,
}
ALLOWED_CATEGORY_IDS = {
    1413837443114995712,
    1413834608663072808,
    1413850351056064572,
    1420139960878501978,
    1413975891184451771,
}
PUBLISH_PANEL_TEXT = (
    "📝 **RADIM | Publikování příspěvků**\n"
    "Potřebuješ zveřejnit nový příspěvek v příručce RADIM?\n"
    "Klikni na tlačítko níže, vyber cílový kanál a připrav klasickou Discord zprávu.\n"
    "Zpráva se odešle až po potvrzení náhledu."
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("ThreadGuard")

intents = discord.Intents.default()
intents.guilds = True


def is_editor(member):
    return isinstance(member, discord.Member) and any(
        role.id in EDITOR_ROLE_IDS for role in member.roles
    )


class PublishConfirmView(discord.ui.View):
    def __init__(self, bot, channel_id, title, body, author_id):
        super().__init__(timeout=180)
        self.bot = bot
        self.channel_id = channel_id
        self.title_text = title
        self.body_text = body
        self.author_id = author_id

    @discord.ui.button(label="Publikovat zprávu", style=discord.ButtonStyle.success, emoji="📨")
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Tento náhled vytvořil někdo jiný. Vytvoř si vlastní příspěvek.",
                ephemeral=True
            )
            return
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové role Editor.",
                ephemeral=True
            )
            return

        channel = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None

        if not isinstance(channel, discord.TextChannel) or channel.category_id not in ALLOWED_CATEGORY_IDS:
            await interaction.response.send_message(
                "Cílový kanál už není dostupný nebo nepatří do povolené kategorie.",
                ephemeral=True
            )
            return

        prefix = f"**{self.title_text}**\n\n"
        first_limit = 2000 - len(prefix)
        chunks = []
        remaining = self.body_text
        first_body = remaining[:first_limit]
        chunks.append(prefix + first_body)
        remaining = remaining[first_limit:]
        while remaining:
            chunks.append(remaining[:2000])
            remaining = remaining[2000:]

        await interaction.response.defer(ephemeral=True)
        try:
            sent_messages = []
            for chunk in chunks:
                sent_messages.append(await channel.send(
                    chunk,
                    allowed_mentions=discord.AllowedMentions.none()
                ))
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(view=self)
            await interaction.followup.send(
                f"✅ Příspěvek byl publikován v {channel.mention} jako {len(sent_messages)} běžná zpráva/zprávy. "
                f"[Otevřít první zprávu]({sent_messages[0].jump_url})",
                ephemeral=True
            )
            log.info(
                "PUBLISHED | author=%s | channel=%s | messages=%s",
                interaction.user.id, channel.id, len(sent_messages)
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "Bot nemá v cílovém kanálu oprávnění Odesílat zprávy.",
                ephemeral=True
            )
        except discord.HTTPException as error:
            log.warning("PUBLISH ERROR | %s", error)
            await interaction.followup.send(
                "Zprávu se nepodařilo odeslat. Zkus to prosím znovu.",
                ephemeral=True
            )


class PublishMessageModal(discord.ui.Modal):
    def __init__(self, bot, channel_id):
        super().__init__(title="Vytvořit příspěvek RADIM")
        self.bot = bot
        self.channel_id = channel_id
        self.message_title = discord.ui.TextInput(
            label="Název zprávy",
            placeholder="Např. Miranda Warning",
            max_length=100,
            required=True
        )
        self.message_body = discord.ui.TextInput(
            label="Obsah zprávy (až 4 000 znaků)",
            placeholder="Tady můžeš rozepsat celý příspěvek. Podporuje Discord Markdown (**tučně**, *kurzíva*, odrážky…).",
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True
        )
        self.add_item(self.message_title)
        self.add_item(self.message_body)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové role Editor.",
                ephemeral=True
            )
            return

        title = self.message_title.value.strip()
        body = self.message_body.value.strip()
        if not title or not body:
            await interaction.response.send_message(
                "Vyplň název i obsah příspěvku.",
                ephemeral=True
            )
            return

        channel = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        channel_name = channel.mention if channel else f"<#{self.channel_id}>"
        preview_embed = discord.Embed(
            title=title[:256],
            description=body,
            color=discord.Color.from_rgb(45, 130, 210)
        )
        await interaction.response.send_message(
            f"**Náhled příspěvku** → {channel_name}\n"
            "Delší obsah bude při publikování rozdělen do navazujících běžných zpráv. "
            "Pokud vše souhlasí, potvrď publikování.",
            embed=preview_embed,
            view=PublishConfirmView(
                self.bot, self.channel_id, title, body, interaction.user.id
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )


class PublishChannelSelect(discord.ui.Select):
    def __init__(self, bot, category):
        channels = sorted(
            (
                channel for channel in category.channels
                if isinstance(channel, discord.TextChannel)
            ),
            key=lambda channel: channel.position
        )
        options = [
            discord.SelectOption(
                label=channel.name[:100],
                value=str(channel.id),
                description=f"#{channel.name}"[:100]
            )
            for channel in channels[:25]
        ]
        super().__init__(
            placeholder="Vyber cílový textový kanál…",
            min_values=1,
            max_values=1,
            options=options
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové oprávněných rolí.",
                ephemeral=True
            )
            return
        channel_id = int(self.values[0])
        channel = interaction.guild.get_channel(channel_id) if interaction.guild else None
        if not isinstance(channel, discord.TextChannel) or channel.category_id not in ALLOWED_CATEGORY_IDS:
            await interaction.response.send_message(
                "Vybraný kanál není dostupný nebo nepatří do povolené kategorie.",
                ephemeral=True
            )
            return
        await interaction.response.send_modal(
            PublishMessageModal(self.bot, channel.id)
        )


class PublishChannelSelectView(discord.ui.View):
    def __init__(self, bot, category):
        super().__init__(timeout=180)
        self.add_item(PublishChannelSelect(bot, category))


class PublishCategorySelect(discord.ui.Select):
    def __init__(self, bot, guild):
        categories = sorted(
            (
                category for category in guild.categories
                if category.id in ALLOWED_CATEGORY_IDS
            ),
            key=lambda category: category.position
        )
        options = [
            discord.SelectOption(
                label=category.name[:100],
                value=str(category.id)
            )
            for category in categories[:25]
        ]
        super().__init__(
            placeholder="Nejprve vyber kategorii…",
            min_values=1,
            max_values=1,
            options=options
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové oprávněných rolí.",
                ephemeral=True
            )
            return
        category_id = int(self.values[0])
        category = interaction.guild.get_channel(category_id) if interaction.guild else None
        if not isinstance(category, discord.CategoryChannel) or category.id not in ALLOWED_CATEGORY_IDS:
            await interaction.response.send_message(
                "Vybraná kategorie není dostupná.",
                ephemeral=True
            )
            return
        channels = [
            channel for channel in category.channels
            if isinstance(channel, discord.TextChannel)
        ]
        if not channels:
            await interaction.response.send_message(
                "V této kategorii nejsou žádné textové kanály.",
                ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Vybraná kategorie: **{category.name}**\nTeď vyber cílový kanál:",
            view=PublishChannelSelectView(self.bot, category),
            ephemeral=True
        )


class PublishCategorySelectView(discord.ui.View):
    def __init__(self, bot, guild):
        super().__init__(timeout=180)
        self.add_item(PublishCategorySelect(bot, guild))


class PublishPanelView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="Vytvořit příspěvek",
        style=discord.ButtonStyle.primary,
        emoji="📝",
        custom_id="radim:publish:create"
    )
    async def create_post(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_editor(interaction.user):
            await interaction.response.send_message(
                "Tuto funkci mohou používat pouze členové role Editor.",
                ephemeral=True
            )
            return
        await interaction.response.send_message(
             "Nejprve vyber kategorii, ve které se nachází cílový kanál:",
            view=PublishCategorySelectView(self.bot, interaction.guild),
            ephemeral=True
        )


class ThreadGuard(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.last_scan = "Not yet scanned"
        self.reopened = 0
        self.lock = asyncio.Lock()
        self.runner = None
        self.publish_panel_checked = False

    async def setup_hook(self):
        self.add_view(PublishPanelView(self))
        self.scanner.start()

    def target(self, guild):
        return GUILD_ID == 0 or guild.id == GUILD_ID

    async def ensure_publish_panel(self):
        channel = self.get_channel(PUBLISH_PANEL_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(PUBLISH_PANEL_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                log.error("PUBLISH PANEL CHANNEL UNAVAILABLE | %s", error)
                return

        if not isinstance(channel, discord.TextChannel):
            log.error("PUBLISH PANEL TARGET IS NOT A TEXT CHANNEL")
            return

        embed = discord.Embed(
            title="✏️ Vytvořit obsah",
            description=(
                "Pomocí tlačítka **Vytvořit příspěvek** můžeš jednoduše zveřejnit "
                "nový obsah v příručce RADIM.\n\n"
                "**Jak to funguje?**\n"
                "1. Klikni na tlačítko **Vytvořit příspěvek**.\n"
                "2. Vyber jednu z povolených kategorií.\n"
                "3. Vyber textový kanál v této kategorii.\n"
                "4. Vyplň název a obsah zprávy.\n"
                "5. Zkontroluj náhled a potvrď publikování.\n\n"
                "**Důležité informace**\n"
                "• Příspěvek bude odeslán jako běžná Discord zpráva, nikoliv embed.\n"
                "• Před odesláním si můžeš zkontrolovat jeho náhled.\n"
                "• Publikování je dostupné pouze pro členy oprávněných rolí.\n"
                "• Výběr kanálů je omezen na určené kategorie RADIM."
            ),
            color=discord.Color.from_rgb(45, 130, 210)
        )
        embed.set_footer(text="RADIM | LAW Enforcement • Publikační systém")

        try:
            async for message in channel.history(limit=100):
                if message.author.id == self.user.id and (
                    message.content == PUBLISH_PANEL_TEXT
                    or any(item.title == "✏️ Vytvořit obsah" for item in message.embeds)
                ):
                    await message.edit(content=None, embed=embed, view=PublishPanelView(self))
                    log.info("PUBLISH EMBED PANEL UPDATED | channel=%s | message=%s", channel.id, message.id)
                    return

            message = await channel.send(embed=embed, view=PublishPanelView(self))
            log.info("PUBLISH EMBED PANEL CREATED | channel=%s | message=%s", channel.id, message.id)
        except discord.Forbidden:
            log.error(
                "CANNOT CREATE PUBLISH PANEL | grant View Channel, Read Message History and Send Messages in %s",
                channel.id
            )
        except discord.HTTPException as error:
            log.error("PUBLISH PANEL ERROR | %s", error)

    async def reopen(self, thread, source):
        if not thread.archived and not thread.locked:
            return False
        try:
            await thread.edit(
                archived=False,
                locked=False,
                reason=f"ThreadGuard automatic reopen: {source}"
            )
            self.reopened += 1
            log.info("REOPENED | %s | %s", thread.name, thread.id)
            return True
        except discord.Forbidden:
            log.warning(
                "FORBIDDEN | %s (%s): grant Manage Threads and access to this thread",
                thread.name, thread.id
            )
        except discord.NotFound:
            log.info("THREAD GONE | %s", thread.id)
        except discord.HTTPException as e:
            log.warning("DISCORD API ERROR | %s | %s", thread.id, e)
        return False

    async def scan_channel(self, channel):
        archived_threads = getattr(channel, "archived_threads", None)
        if not callable(archived_threads):
            return 0, 0

        found = 0
        opened = 0

        for is_private in (False, True):
            if CHANNEL_DELAY:
                await asyncio.sleep(CHANNEL_DELAY)
            try:
                async for thread in archived_threads(
                    limit=None,
                    private=is_private,
                    joined=False
                ):
                    found += 1
                    if await self.reopen(thread, "automatic historical scan"):
                        opened += 1
                    if DELAY:
                        await asyncio.sleep(DELAY)
            except discord.Forbidden:
                log.warning(
                    "NO ACCESS | channel=%s | private=%s | check Manage Threads/access",
                    channel.id, is_private
                )
            except discord.HTTPException as e:
                log.warning(
                    "SCAN ERROR | channel=%s | private=%s | %s",
                    channel.id, is_private, e
                )
            except (AttributeError, TypeError) as e:
                log.warning(
                    "UNSUPPORTED ARCHIVE QUERY | channel=%s | private=%s | %s",
                    channel.id, is_private, e
                )

        return found, opened

    async def scan_guild(self, guild):
        found = 0
        opened = 0
        channels_scanned = 0

        for channel in guild.channels:
            if channel.id == 1458463222117175306:
                log.info("SKIPPED EXCLUDED CHANNEL | %s", channel.id)
                continue
            if not callable(getattr(channel, "archived_threads", None)):
                continue
            channels_scanned += 1
            f, o = await self.scan_channel(channel)
            found += f
            opened += o
            if CHANNEL_DELAY:
                await asyncio.sleep(CHANNEL_DELAY)

        log.info(
            "HISTORICAL SCAN COMPLETE | guild=%s | channels=%s | archived_found=%s | reopened=%s",
            guild.name, channels_scanned, found, opened
        )

    @tasks.loop(seconds=INTERVAL)
    async def scanner(self):
        if self.lock.locked():
            return
        async with self.lock:
            for guild in self.guilds:
                if self.target(guild):
                    await self.scan_guild(guild)
            self.last_scan = discord.utils.utcnow().isoformat()

    @scanner.before_loop
    async def before_scanner(self):
        await self.wait_until_ready()

    async def on_ready(self):
        log.info("ONLINE as %s | guilds=%s | scan_interval=%ss", self.user, len(self.guilds), INTERVAL)
        if not self.publish_panel_checked:
            await self.ensure_publish_panel()
            self.publish_panel_checked = True

    async def on_thread_create(self, thread):
        if thread.parent_id == 1458463222117175306:
            return
        if self.target(thread.guild):
            log.info("NEW THREAD | %s | %s", thread.name, thread.id)
            if thread.archived or thread.locked:
                await self.reopen(thread, "new thread event")

    async def on_thread_update(self, before, after):
        if after.parent_id == 1458463222117175306:
            return
        if self.target(after.guild) and (after.archived or after.locked):
            await self.reopen(after, "archive/lock event")

    async def start_health_server(self):
        async def health(_):
            return web.json_response({
                "status": "ok",
                "bot_connected": self.is_ready(),
                "guild_count": len(self.guilds),
                "last_scan": self.last_scan,
                "reopened_since_start": self.reopened
            })

        app = web.Application()
        async def authorize_api(request):
            supplied = request.headers.get("Authorization", "")
            expected = f"Bearer {PUBLISH_API_TOKEN}"
            if not PUBLISH_API_TOKEN or not __import__("hmac").compare_digest(supplied, expected):
                raise web.HTTPUnauthorized(text="Unauthorized")

        def api_guild():
            if GUILD_ID:
                return self.get_guild(GUILD_ID)
            return self.guilds[0] if self.guilds else None

        async def api_categories(request):
            await authorize_api(request)
            guild = api_guild()
            if guild is None:
                raise web.HTTPServiceUnavailable(text="Bot is not connected to a guild")
            return web.json_response([
                {"id": str(category.id), "name": category.name}
                for category in sorted(guild.categories, key=lambda item: item.position)
                if category.id in ALLOWED_CATEGORY_IDS
            ])

        async def api_channels(request):
            await authorize_api(request)
            guild = api_guild()
            if guild is None:
                raise web.HTTPServiceUnavailable(text="Bot is not connected to a guild")
            try:
                category_id = int(request.query.get("category_id", "0"))
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid category_id")
            if category_id not in ALLOWED_CATEGORY_IDS:
                raise web.HTTPForbidden(text="Category is not allowed")
            category = guild.get_channel(category_id)
            if not isinstance(category, discord.CategoryChannel):
                raise web.HTTPNotFound(text="Category not found")
            return web.json_response([
                {"id": str(channel.id), "name": channel.name}
                for channel in sorted(category.text_channels, key=lambda item: item.position)
            ])

        async def api_publish(request):
            await authorize_api(request)
            guild = api_guild()
            if guild is None:
                raise web.HTTPServiceUnavailable(text="Bot is not connected to a guild")
            try:
                data = await request.json()
                user_id = int(data.get("discord_user_id", 0))
                category_id = int(data.get("category_id", 0))
                channel_id = int(data.get("channel_id", 0))
                title = str(data.get("title", "")).strip()
                body = str(data.get("body", "")).strip()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="Invalid request data")
            if not user_id or not title or not body:
                raise web.HTTPBadRequest(text="Missing required fields")
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                raise web.HTTPForbidden(text="User is not a member of this server")
            if not is_editor(member):
                raise web.HTTPForbidden(text="User does not have a publishing role")
            if category_id not in ALLOWED_CATEGORY_IDS:
                raise web.HTTPForbidden(text="Category is not allowed")
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel) or channel.category_id != category_id:
                raise web.HTTPForbidden(text="Channel does not belong to the selected category")
            prefix = f"**{title[:100]}**\\n\\n"
            limit = 2000 - len(prefix)
            chunks = [prefix + body[:limit]]
            remaining = body[limit:]
            while remaining:
                chunks.append(remaining[:2000])
                remaining = remaining[2000:]
            sent = []
            for chunk in chunks:
                message = await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                sent.append({"id": str(message.id), "url": message.jump_url})
            log.info("WEB PUBLISHED | author=%s | channel=%s | messages=%s", user_id, channel.id, len(sent))
            return web.json_response({"ok": True, "channel_id": str(channel.id), "messages": sent})


        app.router.add_get("/", health)
        app.router.add_get("/health", health)
        app.router.add_get("/api/categories", api_categories)
        app.router.add_get("/api/channels", api_channels)
        app.router.add_post("/api/publish", api_publish)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", PORT).start()
        log.info("Health server listening on %s", PORT)

    async def close(self):
        if self.runner:
            await self.runner.cleanup()
        await super().close()


async def main():
    if not TOKEN:
        raise RuntimeError("Set DISCORD_TOKEN or DISCORD_BOT_TOKEN in Render Environment Variables.")

    bot = ThreadGuard()
    await bot.start_health_server()
    try:
        await bot.start(TOKEN)
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
