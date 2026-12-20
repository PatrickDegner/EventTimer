from string import Formatter

from cogs.bot_i18n import BOT_LANGUAGES, _TEXT, bot_text, translate_command_error


def test_bot_language_catalogs_have_the_same_messages():
    catalogs = [_TEXT[language] for language in BOT_LANGUAGES]

    assert all(catalog.keys() == catalogs[0].keys() for catalog in catalogs[1:])


def test_bot_language_catalogs_use_matching_format_fields():
    formatter = Formatter()
    keys = _TEXT["en"]

    for key in keys:
        expected = {
            field
            for _, field, _, _ in formatter.parse(_TEXT["en"][key])
            if field is not None
        }
        for language in BOT_LANGUAGES - {"en"}:
            actual = {
                field
                for _, field, _, _ in formatter.parse(_TEXT[language][key])
                if field is not None
            }
            assert actual == expected, (language, key)


def test_event_announcement_is_translated_for_all_bot_languages():
    messages = {
        language: bot_text(language, "event_announcement", name="Abyss", timestamp=123)
        for language in BOT_LANGUAGES
    }

    assert "The next Event" in messages["en"]
    assert "Das nächste Event" in messages["de"]
    assert "Следующее событие" in messages["ru"]
    assert all("<t:123:F>" in message for message in messages.values())


def test_command_error_translation_includes_dynamic_timezone():
    message = translate_command_error("ru", "Unknown timezone 'Mars/Phobos'. Use an IANA name like Europe/Berlin or America/New_York.")

    assert "Неизвестный часовой пояс" in message
    assert "Mars/Phobos" in message
