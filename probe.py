import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sniper

for text in ["Il y a 2 jours", "Il y a 7 heures", "Il y a une minute",
             "Il y a 30 minutes", "Il y a 3 semaines", "Il y a 2 mois"]:
    print(text, "->", sniper._age_text_hours(text))

html = '<div itemProp="upload_date"><span class="x">Il y a 4 jours</span></div>'
print("html ->", sniper._upload_age_hours(html))

idx = {"ralph": [(["ralph", "lauren"], 50.0, "Ralph Lauren")],
       "lacoste": [(["lacoste"], 30.0, "Lacoste")]}
for slug in ["jogging-ralph-lauren-beige", "polo-lacoste-rouge", "truc-sans-marque"]:
    print(slug, "->", sniper._slug_brand(slug, idx))
