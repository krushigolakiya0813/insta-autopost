# Instagram Autopost

GitHub Actions har 15 minute mein `scripts/autopost.py` chalata hai. Script captions file padhti hai,
aur jis post ka time ho gaya hai use Instagram ke official API se post kar deti hai. Kya post ho chuka hai,
ye `state/posted.json` mein save hota hai, isliye koi post do baar nahi jaati.

```
insta-autopost/
├── .github/workflows/autopost.yml        ← har 15 min, due posts publish karta hai
├── .github/workflows/refresh-tokens.yml  ← har Monday, tokens refresh karta hai
├── scripts/autopost.py
├── state/posted.json                     ← bot update karta hai, haath se edit mat karna
└── projects/
    └── whiteboard-kids/
        ├── project.json
        ├── English Captions.txt
        └── Posts/01-ready-set-color.mp4 ...
```

---

## Ek baar ka setup

### 1. GitHub repo banao (public)

```bash
cd /Users/developer/Downloads/Icons/insta-autopost
git init -b main
git add .
git commit -m "Instagram autopost setup"
gh repo create insta-autopost --public --source . --push
```

**Public kyun?** Instagram ko image ek public URL se download karni padti hai. Public repo ki file ka
`raw.githubusercontent.com` link chal jaata hai, aur public repo mein Actions ke minutes bhi unlimited free hain.
Tokens GitHub Secrets mein rehte hain, repo mein nahi.
Bas itna dhyan rakhna ki aane wale posts repo mein koi bhi dekh sakta hai.

### 2. Meta app aur Instagram token (sab accounts ke liye ek hi app)

1. https://developers.facebook.com/apps pe jao, **Create app** karo, aur use case
   **"Manage messaging & content on Instagram"** chuno.
2. App dashboard mein **Instagram, phir "API setup with Instagram login"** kholo.
3. **Generate access tokens** section mein **Add account** dabao, Instagram account se login karo,
   phir us account ke saamne **Generate token** dabao. Jo token aaye (`IGAA...` se start hota hai), use copy kar lo.
   - Agar error aaye ki account ko app pe role chahiye, to **App roles, phir Roles, phir Add people,
     phir Instagram Tester** mein username daalo. Phir Instagram pe
     *Settings, Apps and websites, Tester invites* mein invite accept karo, aur step 3 dobara karo.
4. Permissions mein `instagram_business_basic` aur `instagram_business_content_publish` hone chahiye.
5. App ko **Development mode** mein hi rehne do. Apne accounts pe post karne ke liye App Review nahi chahiye.

Doosre Instagram accounts ke liye isi app mein step 3 dobara karo.

### 3. GitHub secrets daalo

Repo mein jao: **Settings, phir Secrets and variables, phir Actions, phir New repository secret**.

| Name | Value |
|---|---|
| `IG_TOKEN` | @krushigolakiya0813 ka token (step 2). Whiteboard aur ThinkMath dono isi account se jaate hain |
| `GH_PAT` | step 4 wala GitHub token |

Har project ka secret name uske `project.json` ke `token_secret` mein likha hota hai. Naya secret name banao to use `.github/workflows/autopost.yml` ke `env:` mein bhi add karna
(jaise `NAYA_TOKEN: ${{ secrets.NAYA_TOKEN }}`). Abhi dono projects `IG_TOKEN` use karte hain, to kuch nahi karna.

### 4. Auto token refresh (`GH_PAT`)

Instagram token 60 din mein expire ho jaata hai. Refresh workflow use har Monday refresh karta hai, aur
agar naya token aaye to `GH_PAT` ki madad se secret update kar deta hai.

- https://github.com/settings/personal-access-tokens/new pe jao.
- **Repository access** mein sirf `insta-autopost` chuno.
- **Repository permissions** mein **Secrets** ko *Read and write* pe set karo.
- Expiry 1 saal rakho, aur calendar mein reminder laga lo.
- Token generate karo aur use `GH_PAT` secret mein daal do.

### 5. Test karo

1. **Actions** tab kholo, **Instagram autopost** chuno, phir **Run workflow** dabao (`dry_run` ticked rehne do).
   Log mein dikhega ki kya post hota, ya agla post kab hai.
2. **Refresh Instagram tokens** workflow bhi ek baar chala ke dekh lo (token 24 ghante se purana hona chahiye).
3. Uske baad kuch karne ki zarurat nahi. Schedule apne aap chalega.

Kisi ek post ko abhi turant post karna ho, to **Run workflow** mein `dry_run` untick karo aur `post_now`
mein uski key daalo, jaise `whiteboard-kids/2026-12-05/day-01`. Saari keys dekhne ke liye
`python3 scripts/autopost.py upcoming --all` chalao.

---

## Naya project ya naya mahina add karna

1. `projects/` mein ek naya folder banao (naam mein space mat rakhna), jaise `second-app` ya `whiteboard-kids-feb`.
2. Usme captions `.txt` file, media folder aur `project.json` daalo. `project.json` ko whiteboard-kids se
   copy karke `instagram_username`, `token_secret` aur `captions_file` badal do.
   Ek hi account ke alag-alag mahine `token_secret` share kar sakte hain.
3. Naya account hai to uska token naye secret mein daalo (step 2 aur 3).
4. Check karo, phir push karo:

```bash
git pull                                    # bot state commit karta hai, isliye pehle pull
python3 scripts/autopost.py check           # format, files aur sizes validate karta hai
python3 scripts/autopost.py upcoming        # agle posts dikhata hai
git add . && git commit -m "Add February posts" && git push
```

Jo campaign khatam ho chuka hai, uska folder delete kar sakte ho taaki repo chhota rahe.

## Captions file ka format

```
DAY 01  /  Sat, 05 Dec 2026  /  8:00 AM IST  /  Reel
Title (sirf tumhare liye, caption mein nahi jaata)
File: 01-ready-set-color.mp4

Caption text...

#hashtags

────────────────────────────────────
```

- Type mein `Reel`, `Image`, `Carousel` (`File: a.jpg, b.jpg, c.jpg`) ya `Story` likh sakte ho.
- Header `DAY 08`, `REEL 09` ya `POST 01` se shuru ho sakta hai. Ek din mein 2 posts hon to alag numbering use karo.
- Reel ka cover lagana ho to `File:` ke turant neeche `Cover: reel-09-cover.jpg` likho (JPG honi chahiye).
- Caption mein `[Your line here]` jaisa placeholder reh gaya ho to script us post ko post nahi karti.
- Images JPG honi chahiye, ratio 4:5 se 1.91:1 ke beech. Videos MP4 ya MOV honi chahiye.
- Agar title bhi caption mein chahiye, to `project.json` mein `"caption_includes_title": true` kar do.

## Kya-kya dhyan rakhna

- **Timing:** GitHub ka cron 5 se 30 minute late chal sakta hai, to 8:00 ka post lagbhag 8:05 se 8:30 ke beech jayega.
- **Late posts:** Agar koi post 12 ghante se zyada late ho jaye (jaise GitHub down tha), to wo *missed* mark hoti hai
  aur tumhe email aata hai. Use `post_now` se post kar do.
- **Failure:** Koi post fail ho to script 3 baar try karti hai. Har fail pe GitHub tumhe email bhejta hai.
- **Trending audio:** API se Instagram ki music library ka audio add nahi hota. Audio video mein hi mix karke rakho.
- **Galat account se bachav:** Script token ka username `project.json` se match karti hai, aur match na ho to post nahi karti.
  Koi caption Instagram pe pehle se ho to bhi dobara post nahi karti.
- **Repo inactivity:** Agar repo mein 60 din tak koi commit na ho, to GitHub scheduled workflows band kar deta hai.
  Posting chalti rahe to bot ke commits isse rok dete hain. Lamba break ho to Actions tab se dobara enable kar dena.
- **File size:** Har file 100 MB se chhoti honi chahiye, aur Git LFS use mat karna.
