"""A user's reference is a source of facts about them, never a limit on what
the model may answer, and the model never narrates a mismatch between the
user's setup and the live conversation (Scott's Kaya interview, 2026-12-11:
7 of 17 live answers opened by explaining that the call was not the HR screen
the prompt was written for). Pinned in every shipped language."""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent / "config" / "remote"
PINS = {
    "": ["do not mention the mismatch, the setup or the reference",
         "never refused and never deflected back to the file",
         "9. When the user's instructions ask for something in every answer"],
    "es": ["no menciones el desajuste, la configuración ni la referencia",
           "nunca se rechaza y nunca se desvía de vuelta al archivo",
           "9. Cuando las instrucciones del usuario piden algo en cada respuesta"],
    "fr": ["ne mentionne ni le décalage, ni la configuration, ni la référence",
           "sans jamais être refusée ni renvoyée au fichier",
           "9. Quand les instructions de l'utilisateur demandent quelque chose dans chaque réponse"],
    "ja": ["食い違い、設定、参考資料には触れないでください",
           "断ったりファイルに話をそらしたりしてはいけません",
           "9. ユーザーの指示がすべての答えに何か"],
    "pt": ["não mencione o descompasso, a configuração nem a referência",
           "nunca recusada e nunca desviada de volta para o arquivo",
           "9. Quando as instruções do usuário pedem algo em toda resposta"],
}
OLD = ["often the most useful thing you can say", "a menudo es lo más útil",
       "souvent le plus utile", "多くの場合いちばん役に立つ発言です",
       "muitas vezes a coisa mais útil"]


@pytest.mark.parametrize("loc", sorted(PINS))
def test_reference_is_facts_not_a_limit_in_every_language(loc):
    name = f"protected-prompts{'.' + loc if loc else ''}.json"
    rules = json.loads((ROOT / name).read_text(encoding="utf-8"))["defaultUserInstructions"]
    for pin in PINS[loc]:
        assert pin in rules, (name, pin)
    for old in OLD:
        assert old not in rules, (name, old)
    assert "—" not in rules and "–" not in rules
