# VAULTX STORE bot

## Chalane ka tarika (Termux / Linux)
1. `pip install -r requirements.txt`
2. `cp .env.example .env`, phir `.env` me `BOT_TOKEN` (@BotFather se) aur `ADMIN_ID` (@userinfobot se) daalo
3. `python bot.py`

## Pehli setting (bot me)
1. `/start`
2. `/setupi tumhara@upi Tumhara Naam`
3. `/admin` > Add File > file, naam, price, details
4. 2 files add karne ke baad Make Combo
5. Dusre account se ek Rs 1 ka test order karke dekho

## Admin commands
- `/admin` panel, `/addfile`, `/combo`, `/setprice`, `/delete`, `/stats`
- `/addcoupon SAVE10 10 50` (10% off, 50 baar), `/delcoupon SAVE10`
- `/setsupport @username` ya numeric ID: Support button ka owner badlo
- `/lock on` / `/lock off`: buyer forward aur save nahi kar payega (default off)
- `/broadcast`, `/backup`

## Dhyan do
- QR sirf payment ke liye hai, payment verify nahi hota. Approve se pehle bank app check karo.
- Data `store.db` me save hota hai. Render ke free plan par restart/redeploy se ye file mit jati hai.
  Termux/VPS par chalao, ya persistent disk lo. `/backup` se copy rakho.
- `.env` file kisi ko mat bhejo, GitHub par mat daalo.
- Bot restart hone par adhura step (jaise screenshot bhejna) reset ho jata hai; "Maine Pay Kar Diya" dobara dabao.
