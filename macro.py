"""Nahrání a přesné přehrání sekvence kliknutí a kláves.

    pip install pynput

    python macro.py record utok              nahraje macros/utok.json
    python macro.py play utok                přehraje jednou
    python macro.py play utok --repeat 10    přehraje 10x (0 = dokud nezmáčkneš F9)
    python macro.py play utok --speed 2      dvojnásobná rychlost

F8 = start, F9 = stop (při nahrávání i kdykoli během přehrávání).
Ukládají se i psané znaky, takže nenahrávej zadávání hesel.
"""
import argparse
import json
import re
import sys
import threading
import time
from pathlib import Path

if sys.platform == "win32":
    # Musí proběhnout před importem pynput, jinak při měřítku displeje
    # jiném než 100 % nesedí souřadnice.
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        ctypes.windll.user32.SetProcessDPIAware()

from pynput import keyboard, mouse

MACRO_DIR = Path(__file__).resolve().parent / "macros"
START_KEY = keyboard.Key.f8
STOP_KEY = keyboard.Key.f9
MOVE_INTERVAL = 0.01  # pohyb myši ukládat nejvýš 100x za sekundu


def key_to_json(key):
    if isinstance(key, keyboard.Key):
        return {"name": key.name}
    # vk = fyzická klávesa; na rozdíl od znaku funguje i pro Ctrl+C apod.
    if key.vk is not None:
        return {"vk": key.vk}
    return {"char": key.char}


def key_from_json(data):
    if "name" in data:
        return keyboard.Key[data["name"]]
    if "vk" in data:
        return keyboard.KeyCode.from_vk(data["vk"])
    return keyboard.KeyCode.from_char(data["char"])


def wait_for(event):
    # Krátké timeouty, aby na Windows fungovalo Ctrl+C.
    while not event.wait(0.2):
        pass


class Recorder:
    def __init__(self):
        self.started = threading.Event()
        self.stopped = threading.Event()
        self.events = []
        self.held = {}  # co je právě stisknuté -> událost, která to pustí
        self.t0 = 0.0
        self.last_move = 0.0

    @property
    def active(self):
        return self.started.is_set() and not self.stopped.is_set()

    def add(self, **event):
        self.events.append({"t": round(time.perf_counter() - self.t0, 4), **event})

    def press(self, ident, **event):
        self.held[ident] = {**event, "down": False}
        self.add(**event, down=True)

    def release(self, ident):
        # Puštění něčeho, co bylo stisknuté už před startem, se ignoruje.
        event = self.held.pop(ident, None)
        if event:
            self.add(**event)

    def on_press(self, key):
        if key == START_KEY:
            if not self.started.is_set():
                self.t0 = time.perf_counter()
                self.started.set()
        elif key == STOP_KEY:
            if self.active:
                self.stopped.set()
                for ident in list(self.held):
                    self.release(ident)
        elif self.active and key is not None:  # None = neznámá klávesa
            data = key_to_json(key)
            self.press(str(data), type="key", key=data)

    def on_release(self, key):
        if self.active and key is not None:
            self.release(str(key_to_json(key)))

    def on_move(self, x, y):
        now = time.perf_counter()
        if self.active and now - self.last_move >= MOVE_INTERVAL:
            self.last_move = now
            self.add(type="move", x=x, y=y)

    def on_click(self, x, y, button, pressed):
        if not self.active:
            return
        if pressed:
            self.press(button, type="click", x=x, y=y, button=button.name)
        elif button in self.held:
            self.held[button].update(x=x, y=y)
            self.release(button)

    def on_scroll(self, x, y, dx, dy):
        if self.active:
            self.add(type="scroll", x=x, y=y, dx=dx, dy=dy)

    def run(self):
        with keyboard.Listener(on_press=self.on_press, on_release=self.on_release), \
                mouse.Listener(on_move=self.on_move, on_click=self.on_click,
                               on_scroll=self.on_scroll):
            print("F8 = začít nahrávat, F9 = ukončit a uložit", flush=True)
            wait_for(self.started)
            print("Nahrávám...", flush=True)
            wait_for(self.stopped)
        # Myš a klávesnice běží ve dvou vláknech.
        return sorted(self.events, key=lambda e: e["t"])


class Player:
    def __init__(self, events, speed):
        self.events = events
        self.speed = speed
        self.stop = threading.Event()
        self.mouse = mouse.Controller()
        self.keyboard = keyboard.Controller()
        self.held = {}

    def sleep_until(self, deadline):
        """Přesné čekání; vrátí False, když uživatel zmáčkl F9."""
        while not self.stop.is_set():
            left = deadline - time.perf_counter()
            if left <= 0:
                return True
            if left > 0.03:
                self.stop.wait(left - 0.02)
            else:
                time.sleep(min(left, 0.001))
        return False

    def send(self, e):
        if e["type"] == "key":
            device, target = self.keyboard, key_from_json(e["key"])
        else:
            self.mouse.position = (e["x"], e["y"])
            if e["type"] == "move":
                return
            if e["type"] == "scroll":
                self.mouse.scroll(e["dx"], e["dy"])
                return
            device, target = self.mouse, mouse.Button[e["button"]]
        if e["down"]:
            self.held[target] = device
            device.press(target)
        else:
            device.release(target)
            self.held.pop(target, None)

    def play_once(self):
        # Časy se počítají od začátku, takže se odchylky nesčítají.
        start = time.perf_counter()
        try:
            for e in self.events:
                if not self.sleep_until(start + e["t"] / self.speed):
                    return False
                self.send(e)
            return True
        finally:
            # Po přerušení nesmí zůstat nic "zaseknuté".
            for target, device in list(self.held.items()):
                device.release(target)
            self.held.clear()

    def run(self, repeat, pause):
        started = threading.Event()

        def on_press(key):
            if key == START_KEY:
                started.set()
            elif key == STOP_KEY and started.is_set():
                self.stop.set()

        with keyboard.Listener(on_press=on_press):
            print("F8 = spustit, F9 = okamžitě zastavit", flush=True)
            wait_for(started)
            done = 0
            while True:
                print(f"Přehrávám {done + 1}/{repeat or '∞'}", flush=True)
                if not self.play_once():
                    break
                done += 1
                if done == repeat or not self.sleep_until(time.perf_counter() + pause):
                    break
        print(f"{'Zastaveno' if self.stop.is_set() else 'Hotovo'}, celých průchodů: {done}")


def macro_path(name):
    if not re.fullmatch(r"[\w-]+", name):
        raise argparse.ArgumentTypeError("použij jen písmena, číslice, _ a -")
    return MACRO_DIR / f"{name}.json"


def number(convert, minimum, exclusive=False):
    def parse(text):
        value = convert(text)
        if not minimum <= value < float("inf") or (exclusive and value == minimum):
            raise argparse.ArgumentTypeError(f"neplatná hodnota: {text}")
        return value
    return parse


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="nahrát sekvenci")
    rec.add_argument("path", metavar="nazev", type=macro_path)
    rec.add_argument("--force", action="store_true", help="přepsat existující")
    play = sub.add_parser("play", help="přehrát sekvenci")
    play.add_argument("path", metavar="nazev", type=macro_path)
    play.add_argument("--repeat", type=number(int, 0), default=1,
                      help="počet opakování, 0 = donekonečna")
    play.add_argument("--speed", type=number(float, 0, exclusive=True), default=1.0,
                      help="násobek rychlosti")
    play.add_argument("--pause", type=number(float, 0), default=0.5,
                      help="sekundy mezi opakováními")
    args = parser.parse_args()

    if args.command == "record":
        if args.path.exists() and not args.force:
            parser.error(f"{args.path} už existuje, pro přepsání přidej --force")
        events = Recorder().run()
        if not events:
            sys.exit("Nic se nenahrálo, soubor neukládám.")
        args.path.parent.mkdir(exist_ok=True)
        args.path.write_text(
            "[\n" + ",\n".join(json.dumps(e) for e in events) + "\n]\n", encoding="utf-8")
        print(f"Uloženo: {args.path} ({len(events)} událostí, {events[-1]['t']:.1f} s)")
    else:
        if not args.path.exists():
            parser.error(f"{args.path} neexistuje, nejdřív ho nahraj")
        events = json.loads(args.path.read_text(encoding="utf-8"))
        Player(events, args.speed).run(args.repeat, args.pause)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nUkončeno.")
