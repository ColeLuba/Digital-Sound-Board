# Digital Sound Board

Play YouTube audio through your microphone in game voice chat. Your real voice keeps working at the same time, and you hear the video in your own headphones.

- **Play any YouTube link** into your mic, with separate volumes for your teammates and for you
- **A pad for every numpad key**, which works while a game is in front and lights up while it plays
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
2. Click **Devices** and check all three boxes:

   | Box | Choose |
   | --- | --- |
   | Your real mic | Your actual microphone |
   | Virtual cable | `CABLE Input (VB-Audio Virtual Cable)` |
   | Your headphones | The headphones you listen with |

3. In your game or Discord, set the microphone (input device) to `CABLE Output (VB-Audio Virtual Cable)`.

**Keep the app open while you play.** Your voice goes through it, so closing it mutes you. When you're done, set your game's microphone back to your real one.

## Use it

### Play a video

Copy a YouTube link and click **Paste & play**. **Video volume for teammates** and **Video volume for you** are separate.

### Fill the pads

The pads match the keys on your numpad.

1. Copy a YouTube link, then click an empty pad. The video's title is filled in for you.
2. Press that numpad key, or click the pad, to play it. Do it again to stop, or press another key to switch.
3. Drag a pad onto another to move or swap them. Right-click a pad to rename it, remove it, or take it off its key.

**Save** keeps a link without putting it on a key. It appears in a list under the pads: double-click to play it, or right-click to put it on a key.

Your game still receives the key press too, so choose keys it doesn't use. Click the **Numpad keys on** pad to turn them all off.

### Make your mic louder

Raise **Your voice volume**. Turn on **Hear myself** to check how you sound.

### Block background noise

1. Click **Set it for me** and stay quiet for 3 seconds, with your usual background noise on.
2. Talk normally. The **Mic pickup** lights turn green while your voice is being sent.
3. If your words get cut off, drag the marker left. If noise gets through, drag it right.

This mutes your mic between sentences. It doesn't remove noise while you're talking.

## Troubleshooting

| Problem | Try this |
| --- | --- |
| Nothing happens when you open the `.bat` file | Run `python yt_to_mic.py` in the app's folder to see the error |
| `No module named 'widgets'` | Keep `widgets.py` in the same folder as `yt_to_mic.py` |
| Any other `No module named ...` | Repeat step 3 of the install |
| `python` or `ffmpeg` isn't found | Reopen PowerShell, or restart your PC |
| No CABLE devices in the list | Restart your PC after installing VB-CABLE, then reopen the app |
| PC sound disappeared after installing VB-CABLE | Windows may have switched to the cable. Set your sound output back to your headphones |
| Teammates can't hear you | Check that the app is open, **Send my voice** is on, and the game's microphone is `CABLE Output` |
| Voice cuts in and out | Drag the **Mic pickup** marker left. Also try turning off noise suppression in your game or Discord |
| Videos stop loading | Update yt-dlp: `python -m pip install -U "yt-dlp[default]"` |
| Numpad keys do nothing in one game | The game may be running as administrator. Run this app as administrator too |

## Good to know

- Settings and saved links are stored in `.yt_to_mic.json` in your user folder. Delete that file to start fresh.
- Links that have a numpad key are looked up when the app opens, so they start quickly.
- Follow your game's voice chat rules, YouTube's terms, and copyright law.

## License

[MIT](LICENSE)
