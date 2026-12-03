import logging

import discord

from rsc.exceptions import ApiError, RscException, error_detail_lines

log = logging.getLogger("rsc.embeds")


class EmbedLimits:
    Total = 6000
    Title = 256
    Description = 4096
    Fields = 25

    class Field:
        Name = 256
        Value = 1024

    class Footer:
        Text = 2048

    class Author:
        Name = 256


def fit_lines(head: str, lines: list[str], limit: int) -> str:
    """`head`, then as many of `lines` as fit within `limit`, then a count of the lines left out."""
    text = head
    for shown, line in enumerate(lines):
        left = len(lines) - shown - 1
        more = f"\n…and {left} more" if left else ""
        if len(text) + 1 + len(line) + len(more) > limit:
            return f"{text}\n…and {len(lines) - shown} more"
        text += f"\n{line}"
    return text


def chunk_text(value: str, limit: int) -> list[str]:
    """Split text into chunks of at most `limit` characters.

    Breaks on paragraphs, then newlines, then spaces. Falls back to a hard
    split if no delimiter is found in a page.
    """
    # Imported here to avoid a circular import (pagify -> utils -> embeds)
    from rsc.utils.pagify import Pagify  # noqa: PLC0415

    chunks = list(
        Pagify(
            text=value,
            delims=("\n\n", "\n", " "),
            priority=True,
            shorten_by=0,
            page_length=limit,
        )
    )

    # Pagify skips whitespace only pages. Always return something.
    return chunks or [value]


def chunk_field_value(value: str) -> list[str]:
    """Split text into chunks that each fit within an embed field value."""
    return chunk_text(value, EmbedLimits.Field.Value)


class BetterEmbed(discord.Embed):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def paginate(self, continued_title: str | None = None) -> list["BetterEmbed"]:
        """Split a description too long for one embed across continuation embeds.

        Breaks on paragraphs, then newlines, then spaces. This embed keeps the
        first page and everything else it has (fields, thumbnail, footer...).
        Continuation embeds get the same color and `continued_title`, or this
        embed's title if not given.

        Send each embed as its own message. The 6000 character total applies
        across every embed in a message, and two full descriptions exceed it.

        Returns:
            This embed alone if the description fits, otherwise it followed by continuation embeds.
        """
        if not self.description or len(self.description) <= EmbedLimits.Description:
            return [self]

        pages = chunk_text(self.description, EmbedLimits.Description)
        self.description = pages[0]
        title = continued_title or self.title
        return [self, *(BetterEmbed(title=title, description=page, color=self.color) for page in pages[1:])]

    def add_long_field(self, name: str, value: str, inline: bool = False, reserve: int = 0) -> str:
        """Add a field, splitting the value across multiple fields if needed.

        Continuation fields are named `{name} (cont.)`. Fields are only added
        while they fit within the embed field count and total character limits.
        `reserve` characters of the total stay free, for a note the caller
        adds when text did not fit.

        Returns:
            Any text that did not fit. Empty string if everything was added.
        """
        name = name[: EmbedLimits.Field.Name]
        continuation = f"{name} (cont.)"[: EmbedLimits.Field.Name]

        # Non-field content counts against the 6000 character total
        overhead = reserve + len(self.title or "") + len(self.description or "")
        if self.footer and self.footer.text:
            overhead += len(self.footer.text)
        if self.author and self.author.name:
            overhead += len(self.author.name)

        chunks = chunk_field_value(value)
        for idx, chunk in enumerate(chunks):
            fname = name if idx == 0 else continuation

            if len(self.fields) >= EmbedLimits.Fields:
                return "".join(chunks[idx:])

            remaining = EmbedLimits.Total - overhead - self.total_field_chars()
            if len(fname) + len(chunk) > remaining:
                return "".join(chunks[idx:])

            self.add_field(name=fname, value=chunk, inline=inline)

        return ""

    def valid_fields(self) -> bool:
        c = 0
        for field in self.fields:
            # Name
            if field.name:
                c += len(field.name)
                if len(field.name) > EmbedLimits.Field.Name:
                    return False

            # Value
            if field.value:
                c += len(field.value)
                if len(field.value) > EmbedLimits.Field.Value:
                    return False

        return not c > EmbedLimits.Total

    def total_field_chars(self) -> int:
        c = 0
        for f in self.fields:
            if f.name:
                c += len(f.name)
            if f.value:
                c += len(f.value)
        return c

    def exceeds_limits(self) -> bool:
        total_chars = 0

        # Title
        if self.title:
            total_chars += len(self.title)
            if len(self.title) > EmbedLimits.Title:
                return True

        # Description
        if self.description:
            total_chars += len(self.description)
            if len(self.description) > EmbedLimits.Description:
                return True

        # Field Count
        if len(self.fields) > EmbedLimits.Fields:
            return True

        # Fields
        for field in self.fields:
            # Name
            if field.name:
                total_chars += len(field.name)
                if len(field.name) > EmbedLimits.Field.Name:
                    return True

            # Value
            if field.value:
                total_chars += len(field.value)
                if len(field.value) > EmbedLimits.Field.Value:
                    return True

        # Footer
        if self.footer and self.footer.text:
            total_chars += len(self.footer.text)
            if len(self.footer.text) > EmbedLimits.Footer.Text:
                return True

        # Author
        if self.author and self.author.name:
            total_chars += len(self.author.name)
            if len(self.author.name) > EmbedLimits.Author.Name:
                return True

        # Total Characters
        return total_chars > EmbedLimits.Total


class BlueEmbed(BetterEmbed):
    """Generic Blue Embed"""

    def __init__(self, **kwargs):
        super().__init__(color=discord.Color.blue(), **kwargs)


class YellowEmbed(BetterEmbed):
    """Generic Yellow Embed"""

    def __init__(self, **kwargs):
        super().__init__(color=discord.Color.yellow(), **kwargs)


class OrangeEmbed(BetterEmbed):
    """Generic Orange Embed"""

    def __init__(self, **kwargs):
        super().__init__(color=discord.Color.orange(), **kwargs)


class RedEmbed(BetterEmbed):
    """Generic Red Embed"""

    def __init__(self, **kwargs):
        super().__init__(color=discord.Color.red(), **kwargs)


class GreenEmbed(BetterEmbed):
    """Generic Green Embed"""

    def __init__(self, **kwargs):
        super().__init__(color=discord.Color.green(), **kwargs)


class LoadingEmbed(YellowEmbed):
    """Generic Loading Embed"""

    def __init__(self, **kwargs):
        title = kwargs.pop("title", "Processing")
        super().__init__(title=title, description="Working on your request. Please wait...", **kwargs)


class SuccessEmbed(GreenEmbed):
    """Generic Success Embed"""

    def __init__(self, **kwargs):
        title = kwargs.pop("title", "Success")
        super().__init__(title=title, **kwargs)


class ErrorEmbed(RedEmbed):
    """Generic Error Embed"""

    def __init__(self, description: str, **kwargs):
        title = kwargs.pop("title", "Error")
        super().__init__(title=title, description=description, **kwargs)


class WarningEmbed(OrangeEmbed):
    """Generic Warning Embed"""

    def __init__(self, **kwargs):
        title = kwargs.pop("title", "Error")
        super().__init__(title=title, **kwargs)


class CooldownEmbed(YellowEmbed):
    """Generic Cooldown Embed"""

    def __init__(self, **kwargs):
        title = kwargs.pop("title", "Error")
        desc = kwargs.pop(
            "description",
            "This command has a cool down period. Please wait a bit before trying again...",
        )
        super().__init__(title=title, description=desc, **kwargs)


class ApiExceptionErrorEmbed(RedEmbed):
    """Generic Error Embed"""

    def __init__(self, exc: RscException, **kwargs):
        title = kwargs.pop("title", "API Error")
        super().__init__(title=title, **kwargs)
        self.description = exc.message or "An unknown error occurred..."
        if isinstance(exc, ApiError):
            if lines := error_detail_lines(exc.extra):
                self.description = fit_lines(f"{self.description}\n", lines, EmbedLimits.Description)
            self.add_field(name="Status", value=exc.status, inline=True)
        self.add_field(name="Type", value=exc.__class__.__name__, inline=True)


class ExceptionErrorEmbed(RedEmbed):
    """Generic Error Embed"""

    def __init__(self, exc_message: str, **kwargs):
        title = kwargs.pop("title", "Error")
        super().__init__(title=title, description=exc_message, **kwargs)


class NotImplementedEmbed(RedEmbed):
    def __init__(self, **kwargs):
        super().__init__(
            title="Not Implemented",
            description="Command has not been implemented yet.",
            **kwargs,
        )
