# Reencode

Shrink your video library by re-encoding it to a smaller HEVC file on your GPU, and manage it all from a web dashboard.

A 1080p or 4K file shrunk to 720p (or a 4K file shrunk to 1080p) often comes out **less than half the size** and still looks great on most screens. Your originals are only replaced once the new file has been checked, so nothing is lost if something goes wrong.

![Dashboard](docs/dashboard.png)

## Features

- **Web dashboard**: see your whole library, what's left to shrink, and how much space you'll save
- **One click** to encode a show or movie, or everything at once, with a queue you can reorder
- **Live progress**: speed, time left for the episode, the show and the whole queue, and a live log
- **Pause, resume or stop** at any time
- **Allow partial**: tick "Allow partial" when queuing in the dashboard (or `--allow-failures` on the command line) and the episodes that worked are replaced even if others in the same title fail
- **Queued jobs survive a dashboard restart**, and each job gets its own log file
- **Encoding hours** (e.g. overnight only), so it stays out of the way while you're watching
- **Profiles for TV and movies**: e.g. TV at 720p and movies at 1080p, with per-title exceptions
- **Keeps your 4K copies** if you like, and handles folders with several versions of the same movie
- **TV shows, movies, home videos**: any folder of videos
- **Safe by design**: every file is checked before it replaces the original
- **Hardware encoding**: AMD, Intel and NVIDIA GPUs, or plain CPU

## Quick start (Docker)

1. Save [`docker-compose.yml`](docker-compose.yml) and change the paths to your folders. Set `PUID`/`PGID` to the owner of your videos (run `id` to find the numbers).
2. Create the config and scratch folders if they don't exist yet (some tools, like Cosmos, won't create them for you):

   ```bash
   mkdir -p /path/to/config /path/to/scratch
   ```

3. Start it:

   ```bash
   docker compose up -d
   ```

4. Get the generated password:

   ```bash
   docker logs reencode
   ```

5. Open `http://<your-server>:8686` and sign in (any username).

### Using Cosmos, Portainer, Unraid or similar

Paste the compose file into their "import compose" or stack screen, or create the container by hand:

| Setting  | Value |
|----------|-------|
| Image    | `ghcr.io/birdtruther/reencode:latest` |
| Port     | `8686` |
| Device   | `/dev/dri` (AMD/Intel GPU) |
| `PUID` / `PGID` | The user/group that owns your videos (run `id` to find them) |
| `TZ`     | Your timezone, e.g. `America/New_York` |
| `REENCODE_DASHBOARD_PASSWORD` | Optional: your own password. Otherwise one is generated and shown in the logs |
| `REENCODE_NOTIFY_URL` | Optional: where to send notifications, see [Notifications](#notifications) |
| `/config`    | Settings, history and logs (keep this) |
| `/transcode` | Scratch space for encodes (an SSD is ideal) |
| `/media/...` | Your libraries, e.g. `/media/TV` and `/media/Movies` |

If your tool has a reverse proxy (Cosmos does), point a URL at port 8686 and let it handle HTTPS.

### Updating

Pull the new image and recreate the container, ideally while nothing is encoding. If something is, it's stopped safely: queue that title again afterwards, and the episodes that already finished are reused.

```bash
docker compose pull && docker compose up -d
```

In Cosmos or Portainer, use their update or recreate button. Your settings, history and password live in `/config` and are kept.

## Organizing your library

Point Reencode at one or more **library folders**. Each show or movie should be in its own folder inside:

```
/media/TV/Backyard Birds/Season 1/Backyard Birds S01E01 1080p.mkv
/media/Movies/Family Reunion (2019)/Family Reunion (2019) 2160p.mp4
```

This is the same layout Plex and Jellyfin use. Videos sitting loose in the library folder itself are skipped.

## Settings

Change these in the dashboard under **Settings**, or edit `reencode.conf` (created on first run).

| Setting | Default | What it does |
|---------|---------|--------------|
| Libraries | auto-detected | Folders that contain your show/movie folders, each marked **TV** or **Movies** |
| TV / Movies resolution | `720` / `1080` | Anything taller gets scaled down to this |
| TV / Movies quality | `32` | Lower = better quality, bigger files. Try 28–32 for `vaapi`, 24–28 for the others |
| TV / Movies 4K files | shrink / keep if another version | See [Profiles and 4K](#profiles-and-4k) |
| Encoder | `vaapi` | `vaapi` (AMD/Intel), `nvenc` (NVIDIA) or `software` (CPU, slow) |
| GPU decoding | `auto` | Also decode on the GPU (faster). Falls back to the CPU for files the GPU can't read |
| Encoding hours | any time | e.g. `01:00-08:00`. Outside these hours encodes pause and resume later |
| Temp folder | `/tmp/reencode` (`/transcode` in Docker) | Where new files are written before they replace the originals |
| Log folder | `~/reencode_logs` (`/config/logs` in Docker) | Full encoder output for each file |

### Notifications

Set `REENCODE_NOTIFY_URL` to get a message when the circuit breaker stops a batch (`failure`) and after each title that encoded or failed anything (`success`, or `warning` if some files failed), with the files processed, space saved and failures. There are no per-file messages, and dry runs send nothing.

Set it as an environment variable or in `reencode.conf`; if both are set, `reencode.conf` wins. Without it, nothing is sent.

Each message is a JSON `POST` with `title`, `body` and `type`, which works with the [Apprise API](https://github.com/caronc/apprise-api). Add `?tag=` to pick an Apprise tag:

```
REENCODE_NOTIFY_URL=http://apprise.local:8000/notify/mykey?tag=media
```

Posts time out after 5 seconds. A failed post only logs a warning and never affects encoding. The space saved is counted before the originals are replaced, so a title that fails or keeps its originals won't actually free that space.

### Profiles and 4K

Every library uses either the **TV** or the **Movies** profile, so shows and movies can be shrunk differently. To change a single show or movie, expand it in the dashboard and pick a resolution under **Shrink to**, or **Never shrink**.

Each profile also decides what happens to **4K files**:

- **Shrink them too**: 4K is shrunk like everything else.
- **Keep if another version**: if a folder has the same movie in 4K and another resolution (e.g. `Movie (2020) - 2160p.mkv` and `Movie (2020) - 1080p.mkv`), the 4K is left alone and only the other copy is shrunk. A 4K file on its own is still shrunk.
- **Always keep**: 4K files are never touched.
- **Keep + make smaller copy**: a 4K file on its own is encoded down to the profile's target resolution and placed *next to* the original — the 4K stays, you gain a smaller copy, and afterwards the pair behaves like any other two-version title. (Also available per-title.)

A single show or movie can override the profile: expand it in the dashboard and pick **4K files** for that title only — **Use profile**, **Keep 4K**, **Shrink 4K**, or **Keep 4K + make 1080p copy** (labeled with that title's target resolution). That setting beats the profile, so it works both ways: keep a 4K copy while shrinking its 1080p copy to 720p, or shrink a solo 4K copy you no longer want to keep even when the profile says "Always keep". Pick the copy option for a 4K-only movie and you get both: the 4K original plus a smaller copy, with subtitles duplicated to match. For movies, versions are judged folder-wide, so a `2160p WEB-DL` copy and a `1080p BluRay` copy in the same folder count as versions of each other.

Resolution is judged the way Plex shows it: widescreen films count by their width, so a 3840×1600 movie is 4K and a 1920×800 one is 1080p. Shrinking keeps the shape of the picture, so a 2.40:1 movie at 720p becomes 1280×534, not a squashed or oversized 16:9 frame. Files with extra video streams (cover art, or the second layer of a Dolby Vision file) are judged by their main picture.

When a folder has several versions of the same video, only one of them is ever shrunk, so they can't overwrite each other. If a small enough version already exists, the others are left as they are.

**Which GPUs work?** AMD Radeon RX 400 series and newer, Intel 6th generation (Skylake) and newer, and NVIDIA GTX 950 and newer. VAAPI always encodes 8-bit HEVC Main: 10-bit sources are converted to 8-bit (nv12), because some GPUs (e.g. AMD Polaris / RX 580) can decode 10-bit HEVC but not encode it.

## Security

- **A password is on by default.** One is generated on first run, printed in the logs, and saved as `.dashboard_password` in the config folder. To choose your own, set `REENCODE_DASHBOARD_PASSWORD`. You get a normal login page in the browser (no browser popup), so password managers can fill it; the login lasts 30 days per browser.
- **Wrong guesses are blocked.** After 10 wrong passwords, that address is locked out for 10 minutes.
- **Reaching it from outside your home:** don't just open port 8686 on your router. Use a VPN like [Tailscale](https://tailscale.com), or a reverse proxy with HTTPS (Cosmos, Caddy, Nginx Proxy Manager, …).
- **Proxy with its own login:** if you've turned that on and removed the port mapping, you can set `REENCODE_DASHBOARD_NO_PASSWORD=1` to avoid logging in twice.

## How your files are kept safe

1. Each video is encoded to a temporary file first.
2. The new file is checked: right resolution and the same length as the original.
3. Only when **every** episode of a show has passed is anything replaced. The new file is copied into place before the original is deleted.
4. If the new file isn't smaller, the original is kept.

Stopping, pausing, a crash or a full disk never replaces a good file with a broken one. All audio tracks and subtitles are kept, and subtitle files next to the video are renamed to match.

## Remote workers (borrow another machine's GPU)

A spare PC can encode queued files using its own GPU or CPU. The worker
downloads a copy, runs the server's ffmpeg command and uploads the result.
The server checks the result before replacing the original. You don't need
to share a library drive. Use a trusted LAN only. Workers have no separate login.

### Set up the Windows desktop worker

1. On the Windows PC, open your Reencode dashboard in a browser to check
   the connection. For a dashboard at `http://media-server:8686`, the server
   address is `media-server` and the port is `8686`.
2. Install [Python 3.9 or newer](https://www.python.org/downloads/windows/)
   with **Add python.exe to PATH** enabled. Install the
   [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)
   if it's missing.
3. On [GitHub](https://github.com/BirdTruther/reencode), choose **Code → Download ZIP**.
   In File Explorer, right-click the ZIP and choose **Extract All**. Copy the
   entire `worker` folder to a writable location such as `C:\Reencode\worker`.
   Stop any terminal worker using the same name with **Ctrl+C**.
4. Double-click **Start Worker.cmd** in that folder. Keep the PC online for
   setup. The launcher installs pywebview in a private Python environment,
   and the worker downloads ffmpeg if needed.
5. In **Connect a worker**, enter **Server address** (hostname or IP only),
   **Port** (default `8686`) and a unique **Worker name** such as `Studio-PC`.
   Click **Connect**. The app reuses `worker_config.json` on later launches.
6. Keep the app open. In the web dashboard, open **Workers**, find your PC
   and set **Workers on this PC** to the number of files to encode at once
   (1–8). Queue a title from **Library** and follow progress on **Dashboard**.

### Run more files on one PC

Start with one and try two if the PC has spare capacity. The app starts
extra workers such as `Studio-PC #2` automatically. They share GPU, CPU,
network bandwidth and temporary storage. Lowering the count lets busy
workers finish first. Restarting the app or dashboard resets the count to one.

**Pause pickups** lets current files finish and pauses new work on this PC.
**Stop** requests that active jobs return to the queue. For files that failed
three times and are still queued, fix the cause first, then use
**Workers → Retry All Failed**.

For a terminal worker, run `python worker/worker.py` from the repository
root and follow the prompts. **Ctrl+C** returns the job to the queue.
The per-PC control requires the desktop app. See the [worker guide](worker/README.md).

## Other ways to run it

<details>
<summary><b>As a system service (without Docker)</b></summary>

Needs `ffmpeg` and `python3` (3.8+). There are no other dependencies.

```bash
git clone https://github.com/BirdTruther/reencode
cd reencode
sudo ./install-service.sh      # starts now and on every boot, prints the address and password
```

Options: `--port 9000`, `--user someone`, `--uninstall`.
</details>

<details>
<summary><b>Run the dashboard by hand</b></summary>

```bash
./dashboard.py                        # Ctrl+C to stop
./dashboard.py --host 127.0.0.1       # only reachable from this machine (no password is generated)
./dashboard.py --tls-cert cert.pem --tls-key key.pem   # built-in HTTPS
```
</details>

<details>
<summary><b>Command line only</b></summary>

```bash
./encodetv                                 # pick a title from a menu
./reencode.sh --all                        # everything in every library
./reencode.sh --show "Backyard Birds"      # one show or movie
./reencode.sh --dry-run --show "Backyard Birds"   # preview only, changes nothing
./reencode.sh --plan --show "Backyard Birds"      # what would happen to each file, and why
./reencode.sh --allow-failures --show "Backyard Birds"  # replace the episodes that worked, even if others fail
./reencode.sh --clear-no-savings           # forget files that once didn't save space, then exit
./reencode.sh --help                       # all options
```
</details>

<details>
<summary><b>Build the Docker image yourself</b></summary>

Clone the repo and replace the `image:` line in `docker-compose.yml` with `build: .`, then run `docker compose up -d --build`.
</details>

## Troubleshooting

**"bind source path does not exist" when creating the container.** One of the folders on the left side of a volume doesn't exist on your server. Create it (`mkdir -p /path/to/folder`) and deploy again.

**The container won't start and mentions `/dev/dri`.** Your server has no Intel/AMD GPU device. Remove the `devices:` lines from the compose file and use the NVIDIA setup below, or the `software` encoder.

**Encodes fail straight away on a GPU.** Check that your GPU supports HEVC encoding: run `vainfo` (or `docker exec reencode vainfo`) and look for `VAProfileHEVCMain : VAEntrypointEncSlice`.
- AMD needs `mesa-va-drivers`.
- Intel needs `intel-media-va-driver`.
- The Docker image already includes both.

**"Permission denied" on `/dev/dri`.** Without Docker, add your user to the `video` and `render` groups (`sudo usermod -aG video,render $USER`), then log out and back in. With Docker, check that `/dev/dri` is passed to the container.

**Something else failed.** Open **Recent jobs** in the dashboard and click **Log**. Full details for each file are in the `logs` folder.

**A file keeps being skipped even though you changed quality.** Files that once didn't save space are skipped, but that skip is tied to the encoder, quality and target you used at the time — changing any of those retries the file. To retry without changing anything, use **Clear "no savings" list** in Settings, or `./reencode.sh --clear-no-savings`.

**NVIDIA with Docker.** Install the NVIDIA Container Toolkit, use the commented `deploy:` section in `docker-compose.yml` instead of `/dev/dri`, and pick **NVENC** as the encoder in Settings.

## Support

If Reencode helps you save space, you can [support BirdTruther on Ko-fi](https://ko-fi.com/birdtruther).
Every feature is free to use.

## License

[GPL-3.0](LICENSE). You're free to use, change and share Reencode. If you distribute a modified version, share its source under the same license.
