import threading
import os
import time

stop_alarm = False  # same global flag used in bot

def play_alarm():
    """
    Plays alarm in background and stops when stop_alarm = True.
    """
    global stop_alarm
    stop_alarm = False

    def _play():
        for _ in range(50):  # slices of sound loop
            if stop_alarm:
                break
            os.system("afplay alarm.mp3")
            time.sleep(0.05)

    t = threading.Thread(target=_play)
    t.daemon = True
    t.start()


# --------------------------
# TEST ALARM
# --------------------------
print("Playing alarm for 3 seconds...")
play_alarm()

time.sleep(3)

print("Stopping alarm now.")
stop_alarm = True

time.sleep(1)
print("Done.")
