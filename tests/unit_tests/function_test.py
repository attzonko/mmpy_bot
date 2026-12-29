import asyncio
import re
from unittest import mock

import click
import pytest

from mmpy_bot import ExamplePlugin, Settings, listen_to
from mmpy_bot.driver import Driver
from mmpy_bot.function import Function, MessageFunction, WebHookFunction, listen_webhook
from mmpy_bot.plugins import PluginManager
from mmpy_bot.plugins.base import generate_plugin_help
from mmpy_bot.webhook_server import NoResponse
from mmpy_bot.wrappers import WebHookEvent

from .event_handler_test import BOT_ID, create_message


class TestFunction:
    def test_is_coroutine(self):
        async def coroutine(self, message):
            pass

        assert Function(coroutine, re.compile("")).is_coroutine

        def not_a_coroutine(self, message):
            pass

        assert not Function(not_a_coroutine, re.compile("")).is_coroutine

    def test_wrap_function(self):
        def wrapped():
            pass

        f = Function(wrapped, matcher=re.compile("a"))
        assert f.function is wrapped
        assert f.matcher.pattern == "a"

        # Verify that wrapping an already wrapped function also works
        new_f = Function(f, matcher=re.compile("b"))
        assert new_f.function is wrapped
        assert new_f.matcher.pattern == "b"
        assert f in new_f.siblings

        # Verify that stacks of 3+ wrappers retain every inner sibling.
        # Regression test: previously the inner-most wrapper was dropped
        # because each Function's `.function` already points to the bare
        # callable, so the unwrap loop only captured the immediately-inner
        # wrapper and ignored its own siblings.
        outer = Function(new_f, matcher=re.compile("c"))
        assert outer.function is wrapped
        assert outer.matcher.pattern == "c"
        assert new_f in outer.siblings
        assert f in outer.siblings


def example_listener(self, message):
    # Used to copy the arg specs to mock.Mock functions.
    pass


class TestMessageFunction:
    def test_listen_to(self):
        pattern = "test_regexp"

        def original_function(self, message):
            pass

        wrapped_function = listen_to(pattern, re.IGNORECASE)(original_function)

        assert isinstance(wrapped_function, MessageFunction)
        # Verify that both the regexp and its flags are correct
        assert wrapped_function.matcher == re.compile(pattern, re.IGNORECASE)
        assert wrapped_function.function == original_function

    def test_arguments(self):
        # This function misses the `message` argument
        def function1(self, arg):
            pass

        with pytest.raises(TypeError):
            MessageFunction(function1, matcher=re.compile(""))

        # This function has the correct arguments, but not in the correct order
        def function2(self, arg, message):
            pass

        with pytest.raises(TypeError):
            MessageFunction(function2, matcher=re.compile(""))

        # This function should work just fine
        def function3(self, message):
            pass

        MessageFunction(function3, matcher=re.compile(""))

    def test_click_coroutine(self):
        with pytest.raises(
            ValueError,
            match="Combining click functions and coroutines is currently not supported",
        ):

            @listen_to("")
            @click.command()
            async def coroutine(self, message):
                pass

    def test_wrap_function(self):  # noqa
        def wrapped(self, message, arg1, arg2):
            return arg1, arg2

        f = MessageFunction(wrapped, matcher=re.compile(""))
        # Verify that the arguments are passed and returned correctly
        assert f(create_message(), "yes", "no") == ("yes", "no")

        # Verify that wrapping an already wrapped function also works
        new_f = MessageFunction(f, matcher=re.compile("a"))
        assert new_f.function is wrapped
        assert new_f.matcher.pattern == "a"
        assert f in new_f.siblings

        # Regression test for stacked @listen_to decorators: with 3+
        # decorators every inner wrapper must end up in the outermost
        # MessageFunction's siblings, otherwise PluginsManager will only
        # register the outer two patterns.
        outer = MessageFunction(new_f, matcher=re.compile("b"))
        assert outer.function is wrapped
        assert outer.matcher.pattern == "b"
        assert new_f in outer.siblings
        assert f in outer.siblings

    def test_click_function(self):
        @click.command()
        @click.option("--arg1", type=str, default="nothing")
        @click.option("--arg2", type=str, default="nothing either")
        @click.option("-f", "--flag", is_flag=True)
        def wrapped(self, message, arg1, arg2, flag):
            return arg1, arg2, flag

        f = MessageFunction(wrapped, matcher=re.compile(""))
        # Verify that the arguments are passed and returned correctly
        assert f(create_message(), "--arg1=yes --arg2=no") == ("yes", "no", False)
        assert f(create_message(), "-f --arg2=no") == ("nothing", "no", True)

        # Test that click can handle arguments with unexpected spacing
        # See GitHub issue #338
        assert f(create_message(), "--arg1 'yes' --arg2 no") == ("yes", "no", False)
        assert f(create_message(), "-f   --arg2=nop   --arg1=yes") == (
            "yes",
            "nop",
            True,
        )

        # If an incorrect argument is passed, the error and help string should be returned.
        def mocked_reply(message, response):
            assert "no such option '--nonexistent-arg'" in response.lower()
            assert f.docstring in response

        f.plugin = ExamplePlugin()
        f.plugin.initialize(Driver(), PluginManager([f.plugin]), Settings())
        with mock.patch.object(
            f.plugin.driver, "reply_to", wraps=mocked_reply
        ) as mock_function:
            f(create_message(), "-f --arg2=no --nonexistent-arg")
            mock_function.assert_called_once()

    @mock.patch("mmpy_bot.driver.Driver.user_id", BOT_ID)
    def test_needs_mention(self):  # noqa
        wrapped = mock.create_autospec(example_listener)
        wrapped.__qualname__ = "wrapped"
        f = listen_to("", needs_mention=True)(wrapped)
        f.plugin = ExamplePlugin()
        f.plugin.initialize(Driver(), PluginManager([f.plugin]), Settings())

        # The default message mentions the specified user ID, so should be called
        f(create_message(mentions=[BOT_ID]))
        wrapped.assert_called_once()
        wrapped.reset_mock()

        # No mention, so the function should still only have been called once in total
        f(create_message(mentions=[]))
        wrapped.assert_not_called()

        # But if this is a direct message, we do want to trigger
        f(create_message(mentions=[], channel_type="D"))
        wrapped.assert_called_once()

    @mock.patch("mmpy_bot.driver.Driver.user_id", BOT_ID)
    def test_direct_only(self):
        wrapped = mock.create_autospec(example_listener)
        wrapped.__qualname__ = "wrapped"
        f = listen_to("", direct_only=True)(wrapped)

        # A mention is not a direct message, so shouldn't trigger
        f(create_message(mentions=[BOT_ID], channel_type="O"))
        wrapped.assert_not_called()

        f(create_message(mentions=[], channel_type="D"))
        wrapped.assert_called_once()

    def test_allowed_users(self):
        wrapped = mock.create_autospec(example_listener)
        wrapped.__qualname__ = "wrapped"
        # Create a driver with a mocked reply function
        driver = Driver()

        def fake_reply(message, text):
            assert "you do not have permission" in text.lower()

        driver.reply_to = mock.Mock(wraps=fake_reply)

        f = listen_to("", allowed_users=["Betty"])(wrapped)
        f.plugin = ExamplePlugin()
        f.plugin.initialize(driver, PluginManager([f.plugin]), Settings())

        # This is fine, the names are not caps sensitive
        f(create_message(sender_name="betty"))
        wrapped.assert_called_once()
        wrapped.reset_mock()

        # This is not fine, and we expect the fake reply to be called.
        f(create_message(sender_name="not_betty"))
        wrapped.assert_not_called()
        driver.reply_to.assert_called_once()

    def test_allowed_channels(self):
        wrapped = mock.create_autospec(example_listener)
        wrapped.__qualname__ = "wrapped"
        # Create a driver with a mocked reply function
        driver = Driver()

        def fake_reply(message, text):
            assert "you do not have permission" in text.lower()

        driver.reply_to = mock.Mock(wraps=fake_reply)

        f = listen_to("", allowed_channels=["off-topic"])(wrapped)
        f.plugin = ExamplePlugin()
        f.plugin.initialize(driver, PluginManager([f.plugin]), Settings())

        # This is fine, the names are not caps sensitive
        f(create_message(channel_name="off-topic"))
        wrapped.assert_called_once()
        wrapped.reset_mock()

        # This is not fine, and we expect the fake reply to be called.
        f(create_message(channel_name="town-square"))
        wrapped.assert_not_called()
        driver.reply_to.assert_called_once()

    def test_allowed_channels_silence_fail_msg(self):
        wrapped = mock.create_autospec(example_listener)
        wrapped.__qualname__ = "wrapped"
        # Create a driver with a mocked reply function
        driver = Driver()

        def fake_reply(message, text):
            assert "you do not have permission" in text.lower()

        driver.reply_to = mock.Mock(wraps=fake_reply)

        f = listen_to("", allowed_channels=["off-topic"], silence_fail_msg=True)(
            wrapped
        )
        f.plugin = ExamplePlugin()
        f.plugin.initialize(driver, PluginManager([f.plugin]), Settings())

        # This is fine, the names are not caps sensitive
        f(create_message(channel_name="off-topic"))
        wrapped.assert_called_once()
        wrapped.reset_mock()

        # This is not fine, and we expect the fake reply not to be called.
        f(create_message(channel_name="town-square"))
        wrapped.assert_not_called()
        driver.reply_to.assert_not_called()


class TestMessageHelp:
    @pytest.mark.parametrize("argument", ["--help", "--unknown"])
    def test_click_multiline_help(self, argument):
        @listen_to("dummy")
        @click.command()
        @click.option("--opt", help="Help text for option")
        def dummy(self, message, opt):
            """A description of the command.

            More information here.

            \b
            first line
              indented line
            """
            pytest.fail("The callback should not run")

        dummy.plugin = mock.Mock()
        message = mock.Mock()
        dummy(message, argument)
        reply = dummy.plugin.driver.reply_to
        reply.assert_called_once()
        assert reply.call_args.args[0] is message
        prefix, body = reply.call_args.args[1].split("\n", 1)
        if argument == "--help":
            assert prefix == "Requested `--help`:"
        else:
            assert "no such option" in prefix.lower()
            assert argument in prefix

        with click.Context(dummy.function, info_name="dummy") as ctx:
            expected = dummy.function.get_help(ctx)
        assert body == expected
        assert body.count("A description of the command.") == 1
        assert body.count("More information here.") == 1
        assert "first line\n    indented line" in body
        (info,) = generate_plugin_help({dummy.matcher: [dummy]})
        assert info.docheader == "A description of the command."
        assert info.docfull == expected

    @pytest.mark.parametrize(
        "doc, help_text, preamble",
        [
            (None, None, ""),
            ("", "Explicit help.", ""),
            ("    \n  ", "Explicit help.", ""),
            ("Summary.\n    Details.", "Summary.\nDetails.", ""),
            ("Summary.", "Summary.", ""),
            ("Summary.\n\fAppendix.", "Summary.", ""),
            ("Summary.\n\fAppendix.", "Details.", "Summary.\n\n"),
            ("Summary.", "More details.", "Summary.\n\n"),
        ],
    )
    def test_click_help_sources(self, doc, help_text, preamble):
        def callback(self, message):
            pytest.fail("The callback should not run")

        callback.__doc__ = doc
        command = click.command(help=help_text)(callback)
        listener = listen_to("dummy")(command)
        listener.plugin = mock.Mock()
        with click.Context(command, info_name="dummy") as ctx:
            expected = preamble + command.get_help(ctx)
        (info,) = generate_plugin_help({listener.matcher: [listener]})
        assert info.docheader == (doc or "").split("\n", 1)[0]
        assert info.docfull == expected
        message = mock.Mock()
        listener(message, "--help")
        listener.plugin.driver.reply_to.assert_called_once_with(
            message, f"Requested `--help`:\n{expected}"
        )

    @pytest.mark.parametrize(
        "original, explicit, keep_notes",
        [
            ("fold card\nprint label", "fold card print label", True),
            ("fold card\n  print label", "fold card\nprint label", True),
            ("fold  card\nprint label", "fold card\nprint label", True),
            ("fold card\nprint label", "fold card\nprint label", False),
            ("fold card\n  print label", "fold card\n  print label", False),
            ("    fold card\n      print label", "fold card\n  print label", False),
        ],
    )
    def test_preformatted_help(self, original, explicit, keep_notes):
        def callback(self, message):
            pytest.fail("The callback should not run")

        header = "Try these.\n\n\b\n"
        callback.__doc__ = header + original
        command = click.command(help=header + explicit)(callback)
        listener = listen_to("dummy")(command)
        listener.plugin = mock.Mock()
        with click.Context(command, info_name="dummy") as ctx:
            native = command.get_help(ctx)
        expected = (callback.__doc__ + "\n\n" if keep_notes else "") + native
        (info,) = generate_plugin_help({listener.matcher: [listener]})
        assert info.docheader == "Try these."
        assert info.docfull == expected
        message = mock.Mock()
        listener(message, "--help")
        listener.plugin.driver.reply_to.assert_called_once_with(
            message, f"Requested `--help`:\n{expected}"
        )

    def test_replaced_help_paragraph(self):
        calls = []

        class Card(click.Command):
            def format_help_text(self, ctx, formatter):
                calls.append(ctx.info_name)
                formatter.write_paragraph()
                formatter.write_text("Printer card.")

        @click.option("--mode", help="print")
        def callback(self, message, mode):
            pytest.fail("The callback should not run")

        # The same word in the usage line and option table is not a description.
        callback.__doc__ = "print"
        listener = listen_to("print")(click.command(cls=Card)(callback))
        assert calls == ["print"]
        assert listener.docstring.startswith("print\n\n")
        assert "Printer card." in listener.docstring
        assert listener.docstring.count("print") == 3

    def test_group_with_custom_catalog(self):
        class Catalog(click.Group):
            def get_help(self, ctx):
                return "Catalog\n" + "\n".join(self.list_commands(ctx))

        @click.group(cls=Catalog)
        def group(self, message):
            """Print a booklet."""

        group.add_command(click.Command("bind"))
        listener = listen_to("books")(group)
        assert listener.docstring == "Print a booklet.\n\nCatalog\nbind"

    def test_narrow_help_is_rendered_once(self):
        rendered = []

        class Narrow(click.Command):
            def get_help(self, ctx):
                ctx.terminal_width = 24
                text = super().get_help(ctx)
                rendered.append(text)
                return text

        @listen_to("books")
        @click.command(cls=Narrow)
        def listener(self, message):
            """Choose a printer for the next booklet.

            Set the paper size before printing.
            """

        assert rendered == [listener.docstring]
        assert "Choose a printer for the next booklet." not in listener.docstring

    def test_context_formatter_is_respected(self, monkeypatch):
        calls = []

        class PressFormatter(click.HelpFormatter):
            def write_usage(self, *args, **kwargs):
                calls.append("usage")
                self.write("[Press style]\n")
                super().write_usage(*args, **kwargs)

        monkeypatch.setattr(click.Context, "formatter_class", PressFormatter)

        @listen_to("books")
        @click.command()
        def listener(self, message):
            """Bind a book."""

        assert calls == ["usage"]
        assert listener.docstring.startswith("[Press style]\n")
        assert listener.docstring.count("Bind a book.") == 1

    def test_formatter_output_is_read_once(self, monkeypatch):
        reads = []
        getvalue = click.HelpFormatter.getvalue

        def record_read(formatter):
            text = getvalue(formatter)
            reads.append(len(text))
            return text

        monkeypatch.setattr(click.HelpFormatter, "getvalue", record_read)

        @listen_to("books")
        @click.command()
        def listener(self, message):
            """Sort books."""

        assert len(reads) == 1

    def test_deprecated_help_with_a_shared_prefix(self):
        class Index(click.Command):
            def format_help_text(self, ctx, formatter):
                formatter.write_paragraph()
                formatter.write_text("Sorting information from the index.")

        def callback(self, message):
            pytest.fail("The callback should not run")

        callback.__doc__ = "Sort"
        command = click.command(cls=Index, deprecated=True)(callback)
        listener = listen_to("books")(command)
        assert listener.docstring.startswith("Sort\n\n")
        assert "Sorting information from the index." in listener.docstring

    def test_narrow_word_boundaries(self):
        class Narrow(click.Command):
            def get_help(self, ctx):
                ctx.terminal_width = 20
                return super().get_help(ctx)

        def callback(self, message):
            pytest.fail("The callback should not run")

        callback.__doc__ = "BookletPreparationInstructions"
        for explicit, preamble in [
            (None, ""),
            ("BookletPreparation Instructions", callback.__doc__ + "\n\n"),
        ]:
            command = click.command(cls=Narrow, help=explicit)(callback)
            listener = listen_to("books")(command)
            with click.Context(command, info_name="books") as ctx:
                native = command.get_help(ctx)
            assert callback.__doc__ not in native
            assert listener.docstring == preamble + native

    def test_plain_listener_help(self):
        @listen_to("dummy")
        def dummy(self, message):
            """Plain summary.

            Original details.
            """

        dummy.plugin = mock.Mock()
        (info,) = generate_plugin_help({dummy.matcher: [dummy]})
        assert info.docheader == "Plain summary."
        assert info.docfull == dummy.__doc__


def example_webhook_listener(self, event):
    # Used to copy the arg specs to mock.Mock functions.
    pass


def create_webhook_event():
    return WebHookEvent(body={}, request_id="some_id", webhook_id="some_id")


class TestWebHookFunction:
    def test_listen_webhook(self):
        pattern = "test_regexp"
        wrapped_function = listen_webhook(pattern)(example_webhook_listener)
        assert isinstance(wrapped_function, WebHookFunction)
        # Verify that the regexp is correct
        assert wrapped_function.matcher == re.compile(pattern)
        assert wrapped_function.function == example_webhook_listener

    def test_arguments(self):
        # This function misses the `event` argument
        def function1(self, arg):
            pass

        with pytest.raises(TypeError):
            WebHookFunction(function1, matcher=re.compile(""))

        # This function has the correct arguments, but not in the correct order
        def function2(self, arg, event):
            pass

        with pytest.raises(TypeError):
            WebHookFunction(function2, matcher=re.compile(""))

        # This function should work just fine
        def function3(self, event):
            pass

        WebHookFunction(function3, matcher=re.compile(""))

    def test_click_exception(self):
        with pytest.raises(
            TypeError,
            match="Webhook functions can't be click commands",
        ):
            listen_webhook("")(click.command()(example_webhook_listener))

    def test_ensure_response(self):
        p = ExamplePlugin()
        plugin_manager = PluginManager([p])
        p.initialize(Driver(), plugin_manager, Settings())

        def mock_respond(event, response):
            event.responded = True

        # SCENARIO 1: We wrap a function that does not send a web response
        with mock.patch.object(
            p.driver, "respond_to_web", wraps=mock_respond
        ) as mocked:
            f = WebHookFunction(example_webhook_listener, matcher=re.compile(""))
            f.plugin = p
            event = create_webhook_event()

            f(event)
            # We expect the WebHookFunction to automatically respond NoResponse
            mocked.assert_called_once_with(event, NoResponse)
            assert event.responded

        # SCECNARIO 2: Same scenario as above, but with asyncio
        async def webhook_function(self, event):
            pass

        with mock.patch.object(
            p.driver, "respond_to_web", wraps=mock_respond
        ) as mocked:
            f = WebHookFunction(webhook_function, matcher=re.compile(""))
            f.plugin = p
            event = create_webhook_event()

            # Asyncio helper to emulate running from async function
            async def run():
                await f(event)

            asyncio.run(run())
            # We expect the WebHookFunction to automatically respond NoResponse
            mocked.assert_called_once_with(event, NoResponse)
            assert event.responded

        # SCENARIO 3: We wrap a function that does send a web response
        def webhook_function(self, event):
            self.driver.respond_to_web(event, "Hello!")

        with mock.patch.object(
            p.driver, "respond_to_web", wraps=mock_respond
        ) as mocked:
            f = WebHookFunction(webhook_function, matcher=re.compile(""))
            f.plugin = p
            event = create_webhook_event()

            f(event)
            # We expect the WebHookFunction to not respond anything, since the function
            # itself already responded 'Hello!'.
            mocked.assert_called_once_with(event, "Hello!")
            assert event.responded

        # SCNEARIO 4: Same scenario as above, but with asyncio
        async def webhook_function(self, event):
            self.driver.respond_to_web(event, "Hello!")

        with mock.patch.object(
            p.driver, "respond_to_web", wraps=mock_respond
        ) as mocked:
            f = WebHookFunction(webhook_function, matcher=re.compile(""))
            f.plugin = p
            event = create_webhook_event()

            # Asyncio helper to emulate running from async function
            async def run():
                await f(event)

            asyncio.run(run())
            # We expect the WebHookFunction to not respond anything, since the function
            # itself already responded 'Hello!'.
            mocked.assert_called_once_with(event, "Hello!")
            assert event.responded
