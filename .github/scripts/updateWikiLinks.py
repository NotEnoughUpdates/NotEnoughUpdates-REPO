import itertools
import json
import os
import re
import time
from typing import Any, Optional
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from constants import userAgentHeaders

# Constants
batchSize = 50
itemsDirectory = "items"
urlPrefix = "https://hypixelskyblock.minecraft.wiki/w/"
apiUrl = "https://hypixelskyblock.minecraft.wiki/api.php"
wikiUrlInfoType = "WIKI_URL"
suffixesToRemove = [
    "(Monster)", "(NPC)", "(Rift NPC)", "(Boss)", "(Miniboss)", "(Sea Creature)", "(Animal)",
    "(Mythological Creature)", "(Pest)",
]
colourCodePattern = re.compile(r"§.")
hoeTierPattern = re.compile(" Mk\\. I{1,3}$")
minionLevelPattern = re.compile(r"Minion [IXVixv]+$")
perfectArmorPattern = re.compile(r"Perfect (?:Helmet|Chestplate|Leggings|Boots) - Tier [A-Z]+")
trophyPattern = re.compile("(?:[Ff](?:ish|rog)|Hopper|Jumper) (?:Diamond|Gold|Silver|Bronze)$")

# Items whose page can't be found from their name, e.g. because the name leads to a disambiguation page
pageOverrides = {
    "BAT_CATACOMBS_CREATURE": "Bat (Catacombs)",
    "BAT_CREATURE": "Bat (Private Island)",
    "BINGO_CARD": "Bingo Card (Item)",
    "DESK": "Desk (furniture)",
    "FOLLOWER_SOUL_MINIBOSS": "Sven Packmaster#Minibosses",
    "MOLE_RIFT_NPC": "Mole (NPC)",
    "PRIMAL_SOUL_MINIBOSS": "Sven Packmaster#Minibosses",
    "SKYBLOCK_SILVERFISH": "Infested House",
    "SLIME_MONSTER": "Slime (Private Island)",
    "UNDEAD_MONSTER": "Undead (Watcher)",
}

# Config
recheckAllLinks = os.environ.get("SHOULD_RECHECK_ALL", "false") == "true"


class ItemFile:
    name: str
    data: dict[str, Any]
    candidates: list[str]
    page: Optional[str]

    def __init__(self, path: str):
        self._path = path
        with open(self._path, "r", encoding="utf-8") as fd:
            self.name = os.path.basename(fd.name)
            self.data = json.load(fd)
        self.candidates = []
        self.page = None

    def write(self) -> None:
        with open(self._path, "w", encoding="utf-8") as fd:
            json.dump(self.data, fd, indent=2, ensure_ascii=False)


class WikiLinkUpdater:
    session = requests.Session()
    retries = Retry(
        total=5,
        backoff_factor=2,
        status_forcelist={429, 500, 502, 503, 504},
        allowed_methods={"GET", "POST"},
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    session.headers.update(userAgentHeaders)

    attemptedLinks = {}
    modifiedCount = 0
    badModifiedCount = 0

    def __init__(self, files: list[ItemFile]):
        self.files = [f for f in files if self.shouldProcess(f)]

    def shouldProcess(self, file: ItemFile) -> bool:
        if "vanilla" in file.data:
            return False

        if file.data["itemid"] == "minecraft:potion":
            return False

        if "FACTION_RABBIT" in file.data["internalname"]:
            return False

        if file.data["internalname"].startswith("ULTIMATE_WISDOM;"):
            return False

        if file.data["internalname"] in pageOverrides:
            return True

        existingInfo = file.data.get("info", [])
        validLinks = [
            link for link in existingInfo if link.startswith(urlPrefix)
        ]
        if validLinks and existingInfo == validLinks and len(validLinks) == 1 and not recheckAllLinks:
            return False

        return True

    def prepareWikiLinks(self) -> None:
        for file in self.files:
            if override := pageOverrides.get(file.data["internalname"]):
                file.page = override
                continue

            formattedName = self.formatNameForSearch(file.data)
            if self.stripColor(file.data["displayname"]).strip() == "Enchanted Book":
                # Prefer the enchantment's own page when the bare name is taken, e.g. "Experience (Enchantment)"
                file.candidates.append(f"{formattedName} (Enchantment)")
            file.candidates.append(formattedName)

    def fetchWikiLinks(self):
        done = 0
        candidate_to_files: dict[str, list[ItemFile]] = {}
        for file in self.files:
            for candidate in file.candidates:
                if candidate_to_files.get(candidate) is None:
                    candidate_to_files[candidate] = []
                candidate_to_files[candidate].append(file)
        candidates = list(candidate_to_files.keys())
        found: set[str] = set()

        for batch in itertools.batched(candidates, batchSize):
            print(f"\rFetching wiki pages... {done}/{len(candidates)}", end="", flush=True)

            response = self.session.get(
                apiUrl,
                params={
                    "action": "query",
                    "format": "json",
                    "titles": "|".join(batch),
                    # "redirects": 1,
                    "prop": "pageprops",
                    "ppprop": "disambiguation",
                    "formatversion": 2,
                }
            )

            if not response.ok:
                print(f"\nFailed to fetch batch ({response.status_code} {response.reason})")
                done += batchSize
                continue

            payload = response.json()
            normalized = {n["from"]: n["to"] for n in payload["query"].get("normalized", [])}
            existingTitles = {
                page["title"] for page in payload["query"]["pages"]
                if not page.get("missing") and not page.get("invalid")
                and "disambiguation" not in page.get("pageprops", {})
            }
            for candidate in batch:
                if normalized.get(candidate, candidate) in existingTitles:
                    found.add(candidate)

            done += batchSize
            time.sleep(0.1)

        print()

        # Use the first candidate that exists, in the order they were added
        for file in self.files:
            if not file.page:
                file.page = next((c for c in file.candidates if c in found), None)

    def processItemFiles(self) -> None:
        for file in self.files:
            print(f"Processing {file.name}...")

            fileModified = False

            if file.page:
                if not file.data.get("infoType"):
                    file.data["infoType"] = wikiUrlInfoType
                    fileModified = True
            else:
                print(f"No page exists for {file.name}, {file.candidates}")

            wikiLink = self.getUrl(file.page)

            infoLinks_auto = []
            if wikiLink:
                infoLinks_auto.append(wikiLink)

            existingInfo = file.data.get("info", [])

            if len(infoLinks_auto) < len(existingInfo):
                continue

            if infoLinks_auto != existingInfo:
                file.data["info"] = infoLinks_auto

                print(f"Modified {file.name}")
                print(f"existing info: {existingInfo}")
                print(f"new info: {infoLinks_auto}")

                fileModified = True

            if fileModified:
                self.modifiedCount += 1
                file.write()

    @classmethod
    def formatNameForSearch(cls, data: dict[str, Any]) -> str:
        itemId = data["internalname"]
        name = cls.stripColor(data["displayname"])
        name = name.strip()
        if name.startswith("[Lvl "):
            name = name.split("] ", 1)[1] + " Pet"

        for suffix in suffixesToRemove:
            if name.endswith(suffix):
                name = name.removesuffix(suffix).strip()
                break

        if name == "Enchanted Book":
            for line in data["lore"]:
                if not line.strip() or "Combinable in Anvil" in line:
                    continue
                ench = re.sub(r"§.", "", line)
                ench = re.sub(r" [IVXLCDM]+$", "", ench)
                return ench

        if match := hoeTierPattern.search(name):
            return name[0:match.start()]

        if name.endswith("Gemstone") and name != "Glossy Gemstone":
            return "Gemstone"

        name = name.removeprefix("◆ ")
        name = name.removeprefix(" ")

        if " Balloon Hat " in name:
            return " ".join(name.split(" ")[1:])

        if ("_GENERATOR_" in itemId and minionLevelPattern.search(name)) or " Rune " in name or trophyPattern.search(
                name):
            return " ".join(name.split(" ")[:-1])

        if name.endswith("Minion Xii Upgrade Stone"):
            return name.replace(" Xii ", " XII ")

        if perfectArmorPattern.fullmatch(name):
            return "Perfect Armor"

        return name

    @staticmethod
    def stripColor(string: str) -> str:
        return colourCodePattern.sub("", string)

    @staticmethod
    def getUrl(page: Optional[str]) -> Optional[str]:
        if not page:
            return None
        return urlPrefix + quote(page.replace(" ", "_"), safe='"#()+,/:')


def main() -> None:
    itemFiles = [f for f in os.listdir(itemsDirectory) if os.path.isfile(os.path.join(itemsDirectory, f))]
    jsonFiles = [f for f in itemFiles if f.endswith('.json')]
    files = []
    for filename in jsonFiles:
        filePath = os.path.join(itemsDirectory, filename)
        file = ItemFile(filePath)
        files.append(file)

    updater = WikiLinkUpdater(files)

    updater.prepareWikiLinks()
    updater.fetchWikiLinks()
    updater.processItemFiles()


if __name__ == "__main__":
    main()
