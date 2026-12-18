# Digital Sound Board

Play YouTube audio through your microphone in game voice chat. Your real voice keeps working at the same time, and you hear the video in your own headphones.

- **Play any YouTube link** into your mic, with separate volumes for your teammates and for you
- **Saved links on numpad keys** that work while a game is in front
- **Mic boost** up to 800%, with a limiter so loud moments don't crackle
- **Background noise blocker** that mutes your mic when you aren't talking

Windows only. Built and tested on Windows 11 with Python 3.13.

## How it works

```
your real mic ───┐
                 ├──► CABLE Input ──► CABLE Output ──► your game's microphone
YouTube audio ───┤
                 └──► your headphones
```

The app mixes your voice and the video, then sends the result to a virtual audio cable. Your game uses the other end of that cable as its microphone.

## Install

### 1. VB-CABLE

Download the free virtual audio cable from [vb-audio.com/Cable](https://vb-audio.com/Cable/). Extract the zip, right-click `VBCABLE_Setup_x64.exe`, choose **Run as administrator**, then restart your PC.

### 2. Python and FFmpeg

In PowerShell:

```powershell
winget install -e --id Python.Python.3.13
winget install -e --id Gyan.FFmpeg
```

Close PowerShell and open it again so it finds them. If you already have Python, version 3.12 or newer is fine.

### 3. Python packages

```powershell
python -m pip install -U "yt-dlp[default]" sounddevice numpy
```

### 4. Deno (recommended)

yt-dlp, which fetches the audio, warns that some YouTube formats may be missing without it.

```powershell
winget install -e --id DenoLand.Deno
```

### 5. This app

On GitHub, click **Code → Download ZIP** and extract it, or clone it:

```powershell
git clone https://github.com/ColeLuba/Digital-Sound-Board.git
```

## Set up

1. Double-click **Start YouTube to Mic.bat**.
2. Under **Devices**, check all three boxes:

   | Box | Choose |
   | --- | --- |
   | Your real mic | Your actual microphone |
   | Virtual cable | `CABLE Input (VB-Audio Virtual Cable)` |
   | Your headphones | The headphones you listen with |

3. In your game or Discord, set the microphone (input device) to `CABLE Output (VB-Audio Virtual Cable)`.

**Keep the app open while you play.** Your voice goes through it, so closing it mutes you. When you're done, set your game's microphone back to your real one.

## Use it

### Play a video

Copy a YouTube link and click **Paste & Play**. **Video volume in mic** is what your teammates hear, and **Video volume for you** is what you hear.

### Save links and use numpad keys

1. Paste a link and click **★ Save link**. The video's title is filled in for you.
2. Select it in the list and choose a key under **Numpad key**.
3. Press the key to play it. Press it again to stop, or press another key to switch.

Your game still receives the key press too, so choose keys it doesn't use. Untick **Numpad keys on** to turn them all off.

### Make your mic louder

Raise **Your voice volume**. Tick **Hear myself** to check how you sound.

### Block background noise

1. Click **Set it for me** and stay quiet for 3 seconds, with your usual background noise on.
2. Talk normally. The **Mic pickup** bar turns green while your voice is being sent.
3. If your words get cut off, drag the red line left. If noise gets through, drag it right.

This mutes your mic between sentences. It doesn't remove noise while you're talking.

## Troubleshooting

| Problem | Try this |
| --- | --- |
| Nothing happens when you open the `.bat` file | Run `python yt_to_mic.py` in the app's folder to see the error |
| `No module named ...` | Repeat step 3 of the install |
| `python` or `ffmpeg` isn't found | Reopen PowerShell, or restart your PC |
| No CABLE devices in the list | Restart your PC after installing VB-CABLE, then reopen the app |
| PC sound disappeared after installing VB-CABLE | Windows may have switched to the cable. Set your sound output back to your headphones |
| Teammates can't hear you | Check that the app is open, **Send my voice** is ticked, and the game's microphone is `CABLE Output` |
| Voice cuts in and out | Drag the red line left. Also try turning off noise suppression in your game or Discord |
| Videos stop loading | Update yt-dlp: `python -m pip install -U "yt-dlp[default]"` |
| Numpad keys do nothing in one game | The game may be running as administrator. Run this app as administrator too |

## Good to know

- Settings and saved links are stored in `.yt_to_mic.json` in your user folder. Delete that file to start fresh.
- Links that have a numpad key are looked up when the app opens, so they start quickly.
- Follow your game's voice chat rules, YouTube's terms, and copyright law.

## License

[MIT](LICENSE)
