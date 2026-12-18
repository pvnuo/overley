# Overley · Browser upload

**BotFather ka existing `BOT_TOKEN` hi chahiye.** Browser se upload karne ke liye Telegram API ID ya API hash ki zarurat nahi hai. Upload page aur Telegram bot ek hi service par chalte hain.

## Railway par setup

1. ZIP extract karo. Andar wale `overley` folder ki files apne project root mein rakho. `Dockerfile`, `requirements.txt`, `bot.py`, `browser_upload.py`, `media.py`, `image_post.py`, `upload.html` aur `upload.js` ek hi folder mein hone chahiye. Railway ko isi folder se build karna hai.
2. Existing `BOT_TOKEN` Railway service ke **Variables** mein rakho. Token ko code, GitHub ya upload page par paste mat karo. Apna purana data folder aur volume preserve karo. Update se pehle `backgrounds.sqlite3` ka backup le lo.
3. Bot ki Railway service mein **Settings → Networking → Public Networking → Generate Domain** select karo. Agar public domain already hai toh use hi rakho. Agar target port puchhe toh service ka detected port select karo. Manual port ke liye `PORT=8080` set karke domain ka target bhi `8080` rakho.
4. Updated project ko deploy karo. Agar domain baad mein generate kiya hai toh ek baar redeploy karo. Bot Railway ka `RAILWAY_PUBLIC_DOMAIN` automatically read karta hai. Sirf ek replica aur ek polling process rakho.
5. Public domain open karne par “Overley is online” dikhega. Upload link ke liye Telegram mein bot ki **private chat** kholo aur `/start` ke baad `/upload` bhejo.

[Railway public networking](https://docs.railway.com/networking/public-networking) · [Railway variables](https://docs.railway.com/variables/reference)

## Video kaise bhejein

- **20 MB tak** — Telegram mein normally bhejo.
- **20 MB se badi video** — **Browser upload** tap karo ya `/upload` bhejo. Agar badi file seedha chat mein bhej di, bot bhi link dega. Telegram ki cloud download limit ki wajah se browser page par original video device se select karna hoga.
- **Upload video** tap karo aur **Video received** tak page khula rakho. Ab page band kar sakte ho. Bot video ko process karke usi private Telegram chat mein MP4 bhejega. Status aur processing errors bhi chat mein milenge.
- **Set background** ke baad Telegram se photo, JPEG, PNG, WebP ya video bhejo. Bade video background ke liye setup ke dauran **Browser upload** tap karo. **Remove background** se saved background clear hoga.
- **Logo mode** ya **Change logo** ke baad large MP4 logo ke liye bhi **Browser upload** use kar sakte ho. Upload ke baad chat mein logo ka background aur placement choose karo. **Background + logo** saved background ke saath 9:16 video banata hai.
- **Logo glass** se **Glass on** ya **Glass off** select karo. Pehli choice tak Logo mode mein glass off aur Background + logo mein on rahega. **Image to video** ka 12-second flow same hai.
- **Auto-compress** default on hai. Off karne par badi videos process nahi hongi. Video complete hone tak mode change mat karo.

## Limits and privacy

Each private link accepts one video and expires after 30 minutes. Anyone with that link can submit the file, so keep it private. A new link revokes the previous pending link. Use `/cancel` to revoke a pending upload. An export already running will continue. The browser sends the file to your bot service in 4 MiB chunks. A connection failure retries the current chunk. If you close or refresh the page partway through, request a fresh link and reselect the file.

The default browser limit is 500 MB per file. You can adjust `MAX_UPLOAD_MB` to suit your disk and hosting limits. Inputs above the original threshold of 20 × 1024 × 1024 bytes target at most 19,500,000 bytes on export. Very long, corrupt or unsupported videos can fail. A shorter SDR MP4 is the easiest retry. Audio is retained when present. The bot uses temporary job folders and removes them after processing. Partial uploads are cleaned up on expiry, cancellation or restart. Browser-uploaded backgrounds and video logos are saved in the SQLite database when you save them. Protect this database and use a persistent volume for settings that should survive redeploys.

The browser never needs your bot token, phone number or login code. Links are held in memory on a single running instance. A restart invalidates them. Existing optional direct-download credentials from a previous installation can still be used. The browser route works with just the bot token and your public HTTPS domain.

## Other hosting or local checks

- On other hosts, set `PUBLIC_BASE_URL` to the public HTTPS origin of the bot service, without a path. Forward traffic to `PORT` (default 8080). Allow HTTP POST bodies of at least 4 MiB and forward the Authorization header. For local testing only, the server also accepts an HTTP loopback origin such as `http://127.0.0.1:8080`. A phone cannot access your computer through its own loopback address.
- Use Python 3.11+, FFmpeg, ffprobe and DejaVu fonts, or build with the included Dockerfile. For local use copy `.env.example` to `.env` and fill in your credentials privately. Run `python -m pip install -r requirements.txt` then `python bot.py`.
- Run `python -m unittest discover -s tests -v` from this directory. The offline suite exercises the upload server on localhost, bot actions with Telegram simulated, the real media encoder and SQLite migrations.
- Missing link or wrong domain? Check that the domain points to this service, redeploy, then request a new link. A proxy error usually means the target port or request size limit needs attention. Use the included Dockerfile so the upload page and its script are copied into the deployment.
