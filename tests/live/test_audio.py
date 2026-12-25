"""The real PipeWire tools, on an audio server of their own whose microphone hears what is played to it."""
from lab import *

def microphone():
    os.makedirs(HOME + "/.config/pipewire/pipewire.conf.d"); open(HOME + "/.config/pipewire/pipewire.conf.d/mic.conf", "w").write('''context.objects = [
  { factory = adapter args = { factory.name = support.null-audio-sink node.name = "room" node.description = "Room" media.class = "Audio/Duplex" audio.position = "FL,FR" object.linger = true monitor.channel-volumes = true } } ]''')
    lab = os.environ["LAB"]; logs = open(OUT + "/pipewire.log", "w"); [subprocess.Popen([c], stdout=logs, stderr=logs) or time.sleep(1.2) for c in ("pipewire", "wireplumber")]
    print(sh("wpctl", "status").stdout[:900])
    provider(); chat.words = "real tools"; chat.brain = lambda m: "Heard."
    ask(); time.sleep(1.2); names = sh("sh", "-c", "ps -eo args | grep '[p]w-record'").stdout; log(names.strip()[:200]); check("records with the real tool", "f32" in names and "/tests/bin" not in names, names)
    import array, math, random, wave
    w = wave.open(HOME + "/w.wav", "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(array.array("h", [int(9000 * math.sin(i * .09) * random.random() * abs(math.sin(i / 2400))) for i in range(24000)]).tobytes()); w.close()
    r = sh("pw-play", "--target", "room", HOME + "/w.wav"); log("played", r.returncode, r.stderr[:200]); check("speech is heard", until(lambda: chat.transcribed > 1 and chat.requests, 8), (chat.transcribed, len(chat.requests))); shot("audio"); time.sleep(1); check("recorder has ended", not sh("sh", "-c", "ps -eo args | grep '[p]w-record'").stdout)

tests(microphone)
