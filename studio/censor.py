"""Masking swear words and insults in the words drawn on a clip (captions and heading).

The word list holds whole words only, so innocent words that merely contain one ("classic", "Scunthorpe")
are left alone. Matching ignores case and keeps the punctuation around a word; an all-caps word stays
all caps ("F*CK"). Indonesian suffixes (-nya, -ku, -mu, -lah, -kah, -pun) are handled too.
"""
import re

# Each masked word keeps the same length as the word it replaces, so captions keep their size and timing.
_WORDS = {
    # English
    "ass": "a**", "asses": "a***s", "asshole": "a**hole", "assholes": "a**holes", "asshat": "a**hat",
    "asshats": "a**hats", "asswipe": "a**wipe",
    "arse": "a*se", "arses": "a*ses", "arsehole": "a*sehole", "arseholes": "a*seholes",
    "bastard": "b*stard", "bastards": "b*stards",
    "bitch": "b*tch", "bitches": "b*tches", "bitched": "b*tched", "bitching": "b*tching", "bitchy": "b*tchy",
    "bitchass": "b*tchass", "sonofabitch": "s*nofab*tch",
    "bollock": "b*llock", "bollocks": "b*llocks",
    "bullshit": "b*llsh*t", "bullshitting": "b*llsh*tting", "bullshitter": "b*llsh*tter",
    "cock": "c*ck", "cocks": "c*cks", "cocksucker": "c*cks*cker", "cocksuckers": "c*cks*ckers", "cockhead": "c*ckhead",
    "crap": "cr*p", "crappy": "cr*ppy",
    "cunt": "c*nt", "cunts": "c*nts", "cunting": "c*nting", "cuntface": "c*ntface",
    "damn": "d*mn", "damned": "d*mned", "damning": "d*mning", "goddamn": "g*dd*mn", "goddamned": "g*dd*mned",
    "dick": "d*ck", "dicks": "d*cks", "dickhead": "d*ckhead", "dickheads": "d*ckheads", "dickface": "d*ckface",
    "dickish": "d*ckish", "dipshit": "d*psh*t", "dumbass": "d*mba**", "dumbasses": "d*mba***s",
    "douche": "d*uche", "douchebag": "d*uchebag", "douchebags": "d*uchebags",
    "fag": "f*g", "fags": "f*gs", "faggot": "f****t", "faggots": "f****ts", "fagot": "f***t", "fagots": "f***ts",
    "fuck": "f*ck", "fucks": "f*cks", "fucked": "f*cked", "fucker": "f*cker", "fuckers": "f*ckers",
    "fucking": "f*cking", "fuckin": "f*ckin", "fuckface": "f*ckface", "fuckhead": "f*ckhead", "fuckheads": "f*ckheads",
    "fuckwit": "f*ckwit", "fuckwits": "f*ckwits", "fuckboy": "f*ckboy", "fuckboys": "f*ckboys", "fuckery": "f*ckery",
    "clusterfuck": "cl*sterf*ck",
    "motherfuck": "m*therf*ck", "motherfucks": "m*therf*cks", "motherfucked": "m*therf*cked",
    "motherfucker": "m*therf*cker", "motherfuckers": "m*therf*ckers", "motherfucking": "m*therf*cking",
    "jackass": "j*cka**", "jackasses": "j*cka***s",
    "nigga": "n***a", "niggas": "n***as", "niggah": "n****h", "niggaz": "n***az",
    "nigger": "n****r", "niggers": "n****rs",
    "piss": "p*ss", "pisses": "p*sses", "pissed": "p*ssed", "pissing": "p*ssing",
    "prick": "pr*ck", "pricks": "pr*cks", "prickhead": "pr*ckhead",
    "pussy": "p*ssy", "pussies": "p*ssies", "pussyhole": "p*ssyhole",
    "retard": "r*tard", "retards": "r*tards", "retarded": "r*tarded", "retarding": "r*tarding",
    "shit": "sh*t", "shits": "sh*ts", "shitted": "sh*tted", "shitting": "sh*tting", "shitty": "sh*tty",
    "shithead": "sh*thead", "shitheads": "sh*theads", "shitface": "sh*tface", "shitbag": "sh*tbag",
    "shitstorm": "sh*tstorm", "shitshow": "sh*tshow", "batshit": "b*tsh*t", "horseshit": "h*rs*sh*t",
    "slut": "sl*t", "sluts": "sl*ts", "slutty": "sl*tty", "slutting": "sl*tting",
    "twat": "tw*t", "twats": "tw*ts", "twathead": "tw*thead",
    "wank": "w*nk", "wanks": "w*nks", "wanked": "w*nked", "wanker": "w*nker", "wankers": "w*nkers", "wanking": "w*nking",
    "whore": "wh*re", "whores": "wh*res", "whoring": "wh*ring", "whorehouse": "wh*rehouse",
    "kike": "k*ke", "kikes": "k*kes", "spic": "sp*c", "spics": "sp*cs", "chink": "ch*nk", "chinks": "ch*nks",
    "wetback": "w*tback", "wetbacks": "w*tbacks", "raghead": "r*ghead", "ragheads": "r*gheads",
    "towelhead": "t*welhead", "coon": "c**n", "coons": "c**ns", "tranny": "tr*nny", "trannies": "tr*nnies",
    "dyke": "d*ke", "dykes": "d*kes", "homo": "h*mo", "homos": "h*mos",
    # Indonesian
    "anjing": "a****g", "anjir": "a***r", "ajg": "a*g", "anjg": "a**g", "asu": "a*u",
    "babi": "b*bi", "bajingan": "b******n", "bangsat": "b*****t", "bangke": "b****e", "bego": "b*go",
    "bencong": "b*****g", "banci": "b*nci", "brengsek": "b******k", "bedebah": "b*****h", "bispak": "b***ak",
    "goblok": "g***ok", "goblog": "g***og", "tolol": "t*lol", "kampret": "k*****t", "keparat": "k*****t",
    "laknat": "l****t", "monyet": "m***et",
    "jancok": "j****k", "jancuk": "j****k", "dancok": "d****k", "dancuk": "d****k", "cok": "c*k",
    "kontol": "k***ol", "kntl": "k**l", "memek": "m*m*k", "pepek": "p*p*k", "peler": "p*ler", "jembut": "j****t",
    "ngentot": "n*****t", "ngentod": "n*****d", "entot": "e***t", "entod": "e***d", "ngewe": "ng*we",
    "colmek": "c****k", "coli": "c*li",
    "tai": "t*i", "taik": "t**k", "tahi": "t*hi",
    "puki": "p*ki", "pukimak": "p***mak", "pukima": "p***ma", "kimak": "k*mak", "pantek": "p****k",
    "sialan": "s***an", "mampus": "m***us", "maho": "m*ho", "perek": "p*r*k", "lonte": "l***e",
    "pelacur": "p****ur", "sundal": "s***al", "jablay": "j***ay",
}

_SUFFIXES = ("nya", "ku", "mu", "lah", "kah", "pun")
_ALPHA = re.compile(r"[A-Za-z]+")


def _mask(part: str) -> str:
    """Mask one run of letters, keeping its capitalisation."""
    low = part.lower()
    masked = _WORDS.get(low)
    if masked is None:
        for suffix in _SUFFIXES:
            if low.endswith(suffix) and len(low) - len(suffix) >= 3:
                stem = _WORDS.get(low[:-len(suffix)])
                if stem:
                    masked = stem + part[-len(suffix):]
                    break
    if masked is None:
        return part
    if part.isupper():
        return masked.upper()
    if part[:1].isupper():
        return masked[:1].upper() + masked[1:]
    return masked


def censor(text) -> str:
    """The text with every listed swear word or insult masked."""
    return _ALPHA.sub(lambda m: _mask(m.group(0)), str(text or ""))
