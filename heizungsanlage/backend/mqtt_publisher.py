"""Die ausgewählten Parameter als Entitäten in Home Assistant.

Jeder Parameter, den jemand in der Oberfläche anhakt, wird hier zu einem
Sensor – mit Einheit, Geräteklasse und, wo es passt, mit
``state_class: total_increasing``. Das Letzte ist das Wichtigste: Daraus baut
Home Assistant von selbst eine Langzeitstatistik, und eine angebundene
Zeitreihendatenbank bekommt den Verlauf ohne weiteres Zutun.

Abgewählte Parameter verschwinden wieder. Die Discovery-Nachricht ist
„retained“, überlebt also das Add-on – ohne aktives Abräumen bliebe für jeden
je angehakten Parameter eine Karteileiche in Home Assistant stehen.
"""
from __future__ import annotations

import json
import os
import logging
import re
import threading
import time

import paho.mqtt.client as mqtt

from bsb import ist_leer, mit_ziel, zerlegen

_LOGGER = logging.getLogger(__name__)

DISCOVERY_PREFIX = "homeassistant"

# Die Kennung steckt in jeder Entitäts-ID (``sensor.heizungsanlage_p72``) und
# in den MQTT-Themen. Sie zu ändern ist teuer: Home Assistant sieht andere
# unique_ids und legt neue Entitäten an, die alten bleiben mit ihrer Historie
# als Karteileichen stehen. Deshalb gibt es ``altes_geraet_abraeumen`` – wer
# umbenennt, räumt hinter sich auf.
DEVICE_ID = "heizungsanlage"


def _slug(text: str) -> str:
    text = (text or "").lower()
    for von, nach in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(von, nach)
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text or "wert"


def ohne_wert(gelesen: dict) -> bool:
    """Hat die Regelung auf diese Abfrage etwas Brauchbares geantwortet?

    Drei Arten von „nein“ kommen vom Bus, und alle drei sahen früher
    verschieden aus:

    * gar nichts – der Parameter stand nicht in der Antwort
    * ``""`` mit ``error`` 7 – „parameter not supported“: Diese Regelung
      kennt die Größe nicht. Der Vorlauffühler einer Anlage, die keinen hat.
    * ``"---"`` – der Parameter ist vorhanden, aber unbelegt (kein Fühler an
      der Klemme)

    Die mittleren beiden als Zeichenkette weiterzugeben wäre schlimm: Ein
    Sensor mit Geräteklasse ``temperature`` kann mit „---“ nichts anfangen
    und fällt auf „nicht verfügbar“ – mitsamt der Meldung im Protokoll.
    """
    if not gelesen:
        return True
    if gelesen.get("error"):
        return True
    return ist_leer(gelesen.get("value"))


def wert_aus_nachricht(text: str) -> str:
    """Den Wert aus einer Meldung von BSB-LAN holen – in jeder MQTT-Art.

    „einfach“ schickt den blanken Wert, „json“ und „rich“ verpacken ihn::

        {"BSB-LAN": {"status": {"8326!0": "77.9"}}}
        {"BSB-LAN": {"parameter": 8326, "value": "1", "desc": "Automatik", …}}

    Unverpackt stünde sonst die ganze Klammer auf der Übersicht. Was sich
    nicht als eine dieser beiden Formen lesen lässt, bleibt, wie es ist.
    """
    text = text.strip()
    if not text.startswith("{"):
        return text
    try:
        inhalt = next(iter(json.loads(text).values()))
        if "status" in inhalt:
            return str(next(iter(inhalt["status"].values()))).strip()
        wert = str(inhalt["value"]).strip()
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return text
    # Aufzählungen kommen bei „einfach“ als „1 - Automatik“ – hier ebenso.
    klartext = str(inhalt.get("desc") or "").strip()
    return f"{wert} - {klartext}" if klartext else wert


def _anschrift() -> dict:
    """Die eigene Anschrift im Docker-Netz von Home Assistant.

    Der Containername ist zugleich der Hostname, unter dem andere Add-ons
    dieses hier erreichen – bei einem Add-on aus einem Repository also
    „<repo-hash>-heizungsanlage“. Er steht nirgends fest im Code, weil er von
    Installation zu Installation verschieden ist.
    """
    import socket
    name = socket.gethostname()
    port = int(os.environ.get("INGRESS_PORT", 8099))
    return {"adresse": f"http://{name}:{port}", "dienst": "heizungsanlage"}


def nummer_der_anmeldung(anmeldung: dict, eigenes) -> str:
    """Welchen Parameter eine Anmeldung von BSB-LAN meint – samt Gerät.

    Die ``unique_id`` beginnt mit der Nummer, das Gerät steht nur im Thema:
    ``~`` ist ``<Präfix>/<Ziel>/<Kategorie>/<Nummer>``.
    """
    nummer = str(anmeldung.get("unique_id") or "").split("-")[0]
    teile = str(anmeldung.get("~") or "").split("/")
    return mit_ziel(nummer, teile[-3] if len(teile) >= 4 else "", eigenes)


class Publisher:
    # Das in BSB-LAN eingestellte Gerät. Dessen Parameter heißen hier ohne
    # Zusatz, die der anderen „8326!1“.
    eigenes_ziel = "0"

    def __init__(self, host, port, user, password, praefix=DEVICE_ID):
        self.praefix = praefix
        self.basis = praefix
        self.verfuegbarkeit = f"{praefix}/availability"
        # Wo dieses Add-on im Docker-Netz zu erreichen ist. Der Heizungsplaner
        # kann das sonst nicht herausfinden: Der Hostname lautet
        # „<repo-hash>-heizungsanlage“, und die Add-on-Liste gibt der
        # Supervisor nur mit Verwalterrechten heraus. Ein Heizungsplaner, der
        # Add-ons starten und löschen dürfte, um einen Namen nachzuschlagen,
        # wäre schlecht zugeschnitten. Also sagen wir ihn selbst an.
        self.anschrift = f"{praefix}/anschrift"
        self.connected = threading.Event()
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                   client_id=f"{DEVICE_ID}-addon")
        if user:
            self._client.username_pw_set(user, password)
        self._client.will_set(self.verfuegbarkeit, "offline", retain=True)
        self._client.on_connect = self._verbunden
        self._client.on_message = self._nachricht
        self._host, self._port = host, int(port or 1883)
        self.on_ready = None
        # Was BSB-LAN selbst über seinen Zustand sagt. Es meldet „online“ auf
        # <Präfix>/status; bleibt es weg, trägt der Broker dort „offline“ ein.
        self._horcht = ""
        self.fremd_stand = {"topic": "", "wert": "", "zeit": 0.0}
        # Was BSB-LAN selbst meldet, kommt hier an: <Präfix>/<Ziel>/<Kat>/<Nr>/status.
        # Alles davon ist „retained“ – ein frisches Abonnement bekommt sofort
        # den letzten Stand jedes Parameters, nicht erst bei der nächsten
        # Änderung. Genau deshalb muss der Manager dieselben Werte nicht ein
        # zweites Mal über den Bus holen.
        self._horcht_werte = ""
        self.fremde_werte = {}
        self.auf_wert = None
        # Die Anmeldungen, die BSB-LAN selbst in Home Assistant vornimmt.
        # Darin steht der Name der Entität – und den darf der Manager
        # richtigstellen, ohne die Anmeldung sonst anzurühren.
        self._horcht_discovery = ""
        self.fremde_discovery = {}

    # ----------------------------------------------------------- Technik ----

    def start(self) -> None:
        self._client.connect_async(self._host, self._port, keepalive=60)
        self._client.loop_start()

    def _verbunden(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            _LOGGER.error("MQTT-Verbindung abgelehnt: %s", reason_code)
            return
        self.connected.set()
        client.publish(self.verfuegbarkeit, "online", retain=True)
        client.publish(self.anschrift, json.dumps(_anschrift()), retain=True)
        if self._horcht:
            client.subscribe(self._horcht)
        if self._horcht_werte:
            client.subscribe(self._horcht_werte)
        if self._horcht_discovery:
            client.subscribe(self._horcht_discovery)
        _LOGGER.info("Mit MQTT-Broker verbunden")
        if self.on_ready:
            self.on_ready()

    def horchen(self, topic: str) -> None:
        """Auf das Zustandsthema von BSB-LAN hören.

        Damit lässt sich der Fall erkennen, der sonst wie „läuft“ aussieht:
        BSB-LAN antwortet auf HTTP, hat aber – etwa nach einem WLAN-Abriss im
        eigenen Zugangspunkt – den MQTT-Teil gar nicht erst gestartet.
        """
        topic = (topic or "").strip()
        if topic == self._horcht:
            return
        if self._horcht and self.connected.is_set():
            self._client.unsubscribe(self._horcht)
        self._horcht = topic
        self.fremd_stand = {"topic": topic, "wert": "", "zeit": 0.0}
        if topic and self.connected.is_set():
            self._client.subscribe(topic)

    def werte_horchen(self, praefix: str) -> None:
        """Die Werte mithören, die BSB-LAN ohnehin verschickt."""
        praefix = (praefix or "").strip("/")
        muster = f"{praefix}/+/+/+/status" if praefix else ""
        if muster == self._horcht_werte:
            return
        if self._horcht_werte and self.connected.is_set():
            self._client.unsubscribe(self._horcht_werte)
        self._horcht_werte = muster
        self.fremde_werte = {}
        if muster and self.connected.is_set():
            self._client.subscribe(muster)

    def ziel_setzen(self, ziel) -> None:
        """Welches Gerät das eingestellte ist – notfalls alles neu einsortieren."""
        if ziel is None or str(ziel) == self.eigenes_ziel:
            return
        self.eigenes_ziel = str(ziel)
        self.fremde_werte = {}
        # Neu abonnieren bringt die „retained“-Werte noch einmal.
        if self._horcht_werte and self.connected.is_set():
            self._client.unsubscribe(self._horcht_werte)
            self._client.subscribe(self._horcht_werte)

    def discovery_horchen(self, an: bool) -> None:
        """Mithören, wie BSB-LAN seine Entitäten in Home Assistant anmeldet."""
        muster = f"{DISCOVERY_PREFIX}/+/BSB-LAN/+/config" if an else ""
        if muster == self._horcht_discovery:
            return
        if self._horcht_discovery and self.connected.is_set():
            self._client.unsubscribe(self._horcht_discovery)
        self._horcht_discovery = muster
        self.fremde_discovery = {}
        if muster and self.connected.is_set():
            self._client.subscribe(muster)

    def discovery_erneuern(self, topic: str, anmeldung: dict) -> None:
        """Eine fremde Anmeldung mit geändertem Namen zurückschreiben.

        Dieselbe ``unique_id``, dieselben Themen – Home Assistant erkennt die
        Entität wieder und übernimmt nur den neuen Namen. Retained, wie das
        Original: Sonst wäre der Name nach dem nächsten Neustart von Home
        Assistant wieder der alte.
        """
        self._publish(topic, json.dumps(anmeldung, ensure_ascii=False))
        self.fremde_discovery[topic] = json.dumps(anmeldung, ensure_ascii=False)

    def discovery_entfernen(self, nr: str) -> None:
        """Eine Anmeldung von BSB-LAN zurücknehmen, die es selbst nicht mehr kennt."""
        for topic, roh in list(self.fremde_discovery.items()):
            try:
                gemeint = nummer_der_anmeldung(json.loads(roh), self.eigenes_ziel)
            except (ValueError, AttributeError):
                continue
            if gemeint == str(nr):
                self._publish(topic, "")
                self.fremde_discovery.pop(topic, None)

    def _nachricht(self, client, userdata, nachricht):
        if self._horcht_discovery and nachricht.topic.endswith("/config"):
            self.fremde_discovery[nachricht.topic] = nachricht.payload.decode(
                "utf-8", "replace")
            return
        if nachricht.topic == self._horcht:
            self.fremd_stand = {"topic": nachricht.topic,
                                "wert": nachricht.payload.decode("utf-8", "replace").strip(),
                                "zeit": time.time()}
            return
        if not self._horcht_werte:
            return
        teile = nachricht.topic.split("/")
        # <Präfix>/<Ziel>/<Kategorie>/<Nummer>/status – die Nummer ist das,
        # was hier zählt; mit dem Ziel zusammen ist sie dieselbe wie im Katalog.
        if len(teile) < 5 or teile[-1] != "status":
            return
        nr = mit_ziel(teile[-2], teile[-4], self.eigenes_ziel)
        wert = wert_aus_nachricht(nachricht.payload.decode("utf-8", "replace"))
        self.fremde_werte[nr] = {"wert": wert, "zeit": time.time()}
        if self.auf_wert:
            self.auf_wert(nr, wert)

    def _publish(self, topic: str, payload: str) -> None:
        if self.connected.is_set():
            self._client.publish(topic, payload, retain=True)

    def abfragen(self, praefix: str, nummern: list) -> None:
        """BSB-LAN auffordern, diese Parameter jetzt zu lesen und zu melden.

        BSB-LAN hört auf ``<praefix>/poll`` und nimmt dort eine
        kommagetrennte Liste entgegen. Damit lässt sich das, was die Firmware
        sonst im festen Takt für alle tut, für einzelne Parameter häufiger
        auslösen – ohne den Bus mit dem Rest zu belegen.

        **Nicht retained.** Ein liegengebliebener Abfragebefehl würde bei jedem
        Verbindungsaufbau erneut zugestellt und den Bus zu Zeiten belasten, zu
        denen ihn niemand darum gebeten hat.
        """
        if not (self.connected.is_set() and praefix and nummern):
            return
        self._client.publish(f"{praefix.strip('/')}/poll",
                             ",".join(str(n) for n in nummern), retain=False)

    def _geraet(self, info: dict) -> dict:
        # Der Gerätename nennt den Regler, nicht das Add-on: In Home Assistant
        # steht dann "WRS-CPU-B2/E" im Gerätebaum und nicht "Add-on".
        regler = ""
        for eintrag in (info or {}).get("geraete") or []:
            if eintrag.get("dev_id") == 0:
                regler = eintrag.get("dev_name") or ""
        return {
            "identifiers": [DEVICE_ID],
            "name": "Heizungsregler" + (f" {regler}" if regler else ""),
            "manufacturer": "Heizungsanlagenmanager über BSB-LAN",
            "model": regler or "unbekannt",
            "sw_version": (info or {}).get("version") or "",
        }

    # -------------------------------------------------------- Entitäten ----

    def schluessel(self, eintrag: dict) -> str:
        """Der Themenname einer Entität – stabil über Umbenennungen hinweg.

        Er hängt an der **Parameternummer**, nicht am Namen: Wer die Anzeige
        umbenennt, soll keine zweite Entität bekommen und die Historie der
        ersten verlieren.
        """
        nummer, ziel = zerlegen(eintrag.get("nr"))
        # Ausgeschrieben, sonst hieße 8326!1 genau wie 8326.1.
        return f"p{_slug(nummer)}" + (f"_ziel{_slug(ziel)}" if ziel else "")

    def discovery(self, auswahl: list, info: dict, vorher: list) -> list:
        """Anmelden, was ausgewählt ist – und abmelden, was fortgefallen ist."""
        geraet = self._geraet(info)
        aktuell = []
        for eintrag in auswahl:
            key = self.schluessel(eintrag)
            aktuell.append(key)
            nutzlast = {
                "name": eintrag.get("anzeige") or eintrag.get("name") or key,
                "unique_id": f"{DEVICE_ID}_{key}",
                "default_entity_id": f"sensor.{DEVICE_ID}_{key}",
                "state_topic": f"{self.basis}/{key}/state",
                "json_attributes_topic": f"{self.basis}/{key}/attributes",
                "availability_topic": self.verfuegbarkeit,
                "device": geraet,
            }
            if eintrag.get("einheit"):
                nutzlast["unit_of_measurement"] = eintrag["einheit"]
            if eintrag.get("device_class"):
                nutzlast["device_class"] = eintrag["device_class"]
            if eintrag.get("state_class"):
                nutzlast["state_class"] = eintrag["state_class"]
            self._publish(f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}/{key}/config",
                          json.dumps(nutzlast))

        for alt in [k for k in (vorher or []) if k not in aktuell]:
            self._publish(f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}/{alt}/config", "")
            self._publish(f"{self.basis}/{alt}/state", "")
            self._publish(f"{self.basis}/{alt}/attributes", "")
            _LOGGER.info("Entität %s abgemeldet", alt)
        return aktuell

    # Diese eine Entität meldet der Manager **immer**, auch wenn BSB-LAN das
    # Melden übernommen hat: Sie sagt nichts über die Heizung, sondern über die
    # Verbindung zu ihr. Und gerade dann wird sie gebraucht – BSB-LANs eigene
    # Discovery kennt kein Verfügbarkeitsthema, seine Entitäten behalten bei
    # einem Funkabriss stundenlang ihren letzten Wert, ohne auszugrauen.
    ERREICHBAR = "bsblan_erreichbar"
    MELDET = "bsblan_meldet"

    def _binaer_anmelden(self, key: str, name: str, info: dict) -> None:
        nutzlast = {
            "name": name,
            "unique_id": f"{DEVICE_ID}_{key}",
            "default_entity_id": f"binary_sensor.{DEVICE_ID}_{key}",
            "state_topic": f"{self.basis}/{key}/state",
            "availability_topic": self.verfuegbarkeit,
            "device_class": "connectivity",
            "entity_category": "diagnostic",
            "payload_on": "ON", "payload_off": "OFF",
            "device": self._geraet(info),
        }
        self._publish(
            f"{DISCOVERY_PREFIX}/binary_sensor/{DEVICE_ID}/{key}/config",
            json.dumps(nutzlast))

    def _binaer(self, key: str, an: bool) -> None:
        self._publish(f"{self.basis}/{key}/state", "ON" if an else "OFF")

    def erreichbarkeit_anmelden(self, info: dict) -> None:
        self._binaer_anmelden(self.ERREICHBAR, "BSB-LAN erreichbar", info)

    def erreichbarkeit(self, erreichbar: bool) -> None:
        self._binaer(self.ERREICHBAR, erreichbar)

    def sendet_anmelden(self, info: dict) -> None:
        self._binaer_anmelden(self.MELDET, "BSB-LAN meldet", info)

    def sendet(self, meldet: bool) -> None:
        self._binaer(self.MELDET, meldet)

    def sendet_abmelden(self) -> None:
        """Meldet der Manager selbst, hat diese Auskunft keinen Gegenstand.

        Eine Entität, die niemand füllt, steht sonst für immer auf ihrem
        letzten Wert – und behauptet etwas über einen Zustand, den es in dieser
        Betriebsart gar nicht gibt.
        """
        self._publish(
            f"{DISCOVERY_PREFIX}/binary_sensor/{DEVICE_ID}/{self.MELDET}/config", "")
        self._publish(f"{self.basis}/{self.MELDET}/state", "")

    def altes_geraet_abraeumen(self, geraet: str, praefix: str,
                               entitaeten: list) -> None:
        """Die Anmeldungen einer früheren Kennung zurücknehmen.

        Discovery-Nachrichten sind „retained“: Sie überleben das Add-on und
        liegen im Broker, bis jemand sie überschreibt. Nach einer Umbenennung
        stünden sonst beide Geräte in Home Assistant – das alte für immer
        „nicht verfügbar“, und niemand wüsste, welches das echte ist.

        Eine leere Nutzlast auf dem Discovery-Thema ist die Abmeldung.
        """
        if not geraet:
            return
        for key in entitaeten or []:
            self._publish(f"{DISCOVERY_PREFIX}/sensor/{geraet}/{key}/config", "")
            self._publish(f"{praefix}/{key}/state", "")
            self._publish(f"{praefix}/{key}/attributes", "")
        self._publish(f"{praefix}/availability", "")
        _LOGGER.info("Alte Kennung %s abgeräumt (%d Entitäten)",
                     geraet, len(entitaeten or []))

    def werte(self, auswahl: list, werte: dict) -> None:
        """Die gelesenen Werte melden."""
        for eintrag in auswahl:
            key = self.schluessel(eintrag)
            gelesen = (werte or {}).get(str(eintrag.get("nr"))) or {}
            # Kein Wert heißt "None" – daraus wird in Home Assistant der
            # Zustand "unbekannt". Das Wort "unknown" wäre für einen Sensor
            # mit Geräteklasse keine gültige Zahl und ließe die Entität auf
            # "unavailable" fallen.
            zustand = "None" if ohne_wert(gelesen) else str(gelesen.get("value"))
            self._publish(f"{self.basis}/{key}/state", zustand)
            self._publish(f"{self.basis}/{key}/attributes", json.dumps({
                "parameter": eintrag.get("nr"),
                "beschreibung": gelesen.get("desc") or "",
                "kategorie": eintrag.get("kategorie_name") or "",
                "fehler": gelesen.get("error"),
                "gelesen_am": gelesen.get("zeit"),
            }))
