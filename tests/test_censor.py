"""Masking swear words and insults in captions, headings and Telegram captions."""
import re
import sys

sys.path.insert(0, ".")
from studio import censor, render, telegram_bot  # noqa: E402

fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


check("fuck becomes f*ck", censor.censor("fuck") == "f*ck", censor.censor("fuck"))
check("n-word is masked", censor.censor("nigger") == "n****r", censor.censor("nigger"))
check("Indonesian words and suffixes are masked",
      (censor.censor("anjingnya"), censor.censor("bangsatmu"), censor.censor("goblok")) ==
      ("a****gnya", "b*****tmu", "g***ok"),
      str((censor.censor("anjingnya"), censor.censor("bangsatmu"), censor.censor("goblok"))))
check("capitalisation is kept", (censor.censor("Fuck"), censor.censor("FUCK")) == ("F*ck", "F*CK"))
check("punctuation around the word is kept", censor.censor('"Fuck!" he said, shit.') == '"F*ck!" he said, sh*t.')
check("innocent words that contain a swear word are untouched",
      censor.censor("classic assassin analysis cocktail Scunthorpe document pass") ==
      "classic assassin analysis cocktail Scunthorpe document pass",
      censor.censor("classic assassin analysis cocktail Scunthorpe document pass"))
check("empty text is safe", censor.censor(None) == "" and censor.censor("") == "")
check("every masked word keeps the length of the word it replaces",
      all(len(v) == len(k) for k, v in censor._WORDS.items()),
      str([(k, v) for k, v in censor._WORDS.items() if len(k) != len(v)]))

words = [{"w": "fuck", "s": 0.1, "e": 0.5}, {"w": "this", "s": 0.6, "e": 0.9},
         {"w": "shit,", "s": 1.0, "e": 1.4}, {"w": "nigger", "s": 1.5, "e": 2.0}]
ass = render.build_ass(words, 0.0, 2.5, "FUCK THIS SHIT", "bounce", ["fuck"], 300, 1300)
check("caption words are masked in the subtitle", "F*CK" in ass and "SH*T" in ass and "N****R" in ass)
check("raw swear words never reach the subtitle file",
      not any(re.search(rf"(?<![A-Z*]){w}(?![A-Z*])", ass) for w in ("FUCK", "SHIT", "NIGGER")))
check("the heading is masked too", "F*CK THIS SH*T" in ass)
hook = render.build_ass([], 0.0, 2.0, "What the hell", "bounce", [], 300, 1300)
check("a clean heading is kept as it was", "What the hell" in hook)

tg = telegram_bot._caption({}, {"title": "Fuck this shit", "score": 80, "start": 0, "end": 30, "hashtags": ["gta"]})
check("the Telegram caption masks the title", "F*ck this sh*t" in tg and "Fuck" not in tg and "shit" not in tg, tg)

print("ALL PASSED" if not fails else f"{len(fails)} failed")
sys.exit(1 if fails else 0)
