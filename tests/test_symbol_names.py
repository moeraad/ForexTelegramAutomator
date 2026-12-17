from src import ai


def test_gold_names_are_xauusd():
    names = ai.symbol_names("XAUUSD")
    assert '"Gold"' in names and '"ذهب"' in names and '"XAUUSD"' not in names


def test_profile_aliases_are_added_once():
    names = ai.symbol_names("XAUUSD", ["gold", "Goldy"])
    assert names.lower().count('"gold"') == 1 and '"Goldy"' in names


def test_unknown_symbol_falls_back_to_itself():
    assert ai.symbol_names("EURUSD") == '"EURUSD"'


def test_prompt_says_gold_is_the_symbol():
    keys = ["header", "vocabulary_table", "compound_messages", "commentary_filter",
            "directional_command_flow", "worked_examples", "shorthand_decode_example"]
    prompt = ai._render_system_prompt_from_data({k: "" for k in keys})
    assert 'The channel also calls XAUUSD: "Gold"' in prompt
