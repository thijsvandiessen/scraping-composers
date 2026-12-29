"""Operas, oratorios and overtures the Dutch and Swedish programmes print under a
translated or misspelt name, with the name the piece goes by.

A title that is one word off is enough for the work matcher to see two pieces, so an
archive that prints "De Toverfluit", "Die Zauberflote" and "Die Zauberflöte" would
give one overture three works. A name two composers used under different titles
("Semiramis", "Cendrillon") is left as printed.
"""

from __future__ import annotations

import re

from ._titles import Rewrites

__all__ = ["OPERA_NAMES"]

_NAMES = {
    # Mozart
    r"(?:(?:die|de) )?(?:za?[eu]+berfl[öoô]t+e|to+verfluit|trollflöjten)": "Die Zauberflöte",
    r"figaro'?s hochzeit|die hochzeit des figaro|le mariage de figaro|(?:(?:le|il) )?nozz[ei] di figaro"
    r"|figaros bröllop|figaro(?=:)": "Le nozze di Figaro",
    r"don juan(?=:)": "Don Giovanni",
    r"(?:la )?clemenza d\w+ tito|titus(?=:)": "La clemenza di Tito",
    r"cosi fan tut+[ie]": "Così fan tutte",
    r"(?:die )?entf[üu]hrung(?: aus de[mn] serail)?|enleveringen(?: ur seraljen)?|seraljen": (
        "Die Entführung aus dem Serail"
    ),
    # Weber
    r"(?:(?:der|den|het) )?(?:fr[ei]y?i?sch[uüû]t?z|vrijschot|frisk?t?ytten)": "Der Freischütz",
    r"(?:der|die) beherr?scher der geister": "Der Beherrscher der Geister",
    # Beethoven
    r"egmond": "Egmont",
    r"k[öo]n(?:ing|ig) ste[po]h?an": "König Stephan",
    r"(?:(?:[sz]ur|der|die) )?weihe de[rs] hauses": "Die Weihe des Hauses",
    # Haydn
    r"(?:(?:de|die) )?(?:schepping|schöpfung)|skapelsen": "Die Schöpfung",
    r"(?:de )?jaargetijden|årstiderna": "Die Jahreszeiten",
    # Mendelssohn
    r"(?:(?:die|de) )?fingal'?s?[- ]?h[öoô]h?le|hebriderna": "The Hebrides (Fingal's Cave)",
    r"(?:(?:zum|ein|en) )?(?:s[ou]mmernachts?[- ]?traum|mi?n?dsommarnattsdröm(?:men)?|sommarnattsdrömmen)": (
        "A Midsummer Night's Dream"
    ),
    r"(?:(?:[sz]u[mr]|die|der|von der) )*(?:mäh?rchen von der )?schönen? melusine|melusin[ae]": (
        "Die schöne Melusine"
    ),
    r"meere?s?[- ]?s?tille(?: und gl[uü]ckliche fahrt| etc)?(?=:)": "Meeresstille und glückliche Fahrt",
    r"ruy-blas": "Ruy Blas",
    # Rossini
    r"(?:(?:il|le|de) )?barbi?er\w* (?:di|die|de|van|i) s[eé]?i?vi\w+": "Il barbiere di Siviglia",
    r"(?:guillaume|wilhelm|willem|w\.) tel+": "Guillaume Tell",
    r"(?:l'|die )?itali\w+ (?:in|en|à|i) (?:l')?alg\w+": "L'italiana in Algeri",
    r"(?:(?:le|la|die) )?(?:si[eè]ge|belagerung|belägringen) (?:(?:de|von|av) )?[ck]orin\w+": (
        "Le siège de Corinthe"
    ),
    r"(?:la )?gazza ladra|la pie voleuse": "La gazza ladra",
    r"(?:la )?don+a del? lago|die jungfer vom see|de jonkvrouw van het meer": "La donna del lago",
    r"le turc en italie|turken i italien": "Il turco in Italia",
    r"(?:l'|il )inganno (?:felice|fortunato)|der glückliche irrthum": "L'inganno felice",
    r"(?:la )?cenerentola": "La Cenerentola",
    r"tr?ancred[io]?": "Tancredi",
    r"othello(?=:)": "Otello",
    # Donizetti
    r"luci[ae] d(?:i|e|ie) lammermo\w+|lucie(?=:)": "Lucia di Lammermoor",
    r"la favorite": "La favorita",
    r"ann[ae] (?:de boulen|bolena)": "Anna Bolena",
    r"lu\w+ borgh?ia": "Lucrezia Borgia",
    r"(?:l')?elisire? d' ?amore": "L'elisir d'amore",
    r"linda di cham\w+": "Linda di Chamounix",
    r"regementets dotter": "La fille du régiment",
    r"b[ei]l[ai]s(?:ario|aire|ar)": "Belisario",
    # Bellini
    r"(?:(?:i|les) )?purita(?:ni|ins)|puritanerna": "I puritani",
    r"il pirata|der pirat": "Il pirata",
    r"(?:la )?so[mn]+am+bul[ae]|der nachtwandlerin|sömngångerskan": "La sonnambula",
    r"(?:montec+h?i|capul+et+i) (?:e|i) (?:capul+et+i|montec+h?i)": "I Capuleti e i Montecchi",
    r"la norma": "Norma",
    # French operas
    r"(?:l[ae] )?mu[eêë]t+e de portici|die stumme v[ao]n portici|het sprakelooze meisje van portici"
    r"|den stumma(?: från (?:portici|pontici))?": "La muette de Portici",
    r"(?:den )?hvita frun|de witte burgtvrouw|la dame blanche": "La dame blanche",
    r"joha?n (?:von|van|i) paris": "Jean de Paris",
    r"cali?f van bagdad|kalifen i bagdad": "Le calife de Bagdad",
    r"vattendragaren|les deux journ[eé]es": "Les deux journées",
    r"(?:les )?abenc[eé]rr?ag\w+": "Les Abencérages",
    r"ana[ck]r[eé]on(?=:)": "Anacréon",
    r"(?:de )?vestaalsche maagd|der vestalin|vestalen": "La Vestale",
    r"fer[dn]\w+ cortez": "Fernand Cortez",
    r"iph\w+ (?:en|in|i) aul\w+": "Iphigenie in Aulis",
    r"iph\w+ (?:en|in|i) taur\w+": "Iphigénie en Tauride",
    r"judinnan|l[ae] juive": "La Juive",
    r"hugu?enotterna": "Les Huguenots",
    r"robert av normandie|robert(?=:)": "Robert le diable",
    r"afrikanskan": "L'Africaine",
    r"profeten(?=:)": "Le prophète",
    r"cornevilles klockor": "Les cloches de Corneville",
    # Verdi
    r"trubaduren|(?:il )?trou?vatore|le trouvère": "Il trovatore",
    r"n[ae]bu[ck]\w+": "Nabucco",
    r"(?:la )?traviata": "La traviata",
    r"(?:un )?ballo in [ms]a?schera": "Un ballo in maschera",
    # German operas
    r"(?:(?:der|le) )?vampyr(?:en)?": "Der Vampyr",
    r"läderlappen": "Die Fledermaus",
    r"muntra fruarna i win?d?sor|die lustigen? weiber von windsor": "Die lustigen Weiber von Windsor",
    r"mästersångar(?:en|ne|na)": "Die Meistersinger von Nürnberg",
    r"den fly\w+ holländaren\.?": "Der fliegende Holländer",
    r"valkyrian": "Die Walküre",
    r"tristan och isolde": "Tristan und Isolde",
}

OPERA_NAMES: Rewrites = tuple(
    (re.compile(rf"(?<!\w)(?:{printed})(?!\w)", re.IGNORECASE), own) for printed, own in _NAMES.items()
)
