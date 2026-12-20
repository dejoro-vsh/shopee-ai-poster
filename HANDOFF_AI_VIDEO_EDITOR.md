# HANDOFF: เชื่อมต่อระบบ `shopee-ai-poster` → `AI-Video-Editor` (9:16 Image-to-Reel Pipeline)

> **เอกสารส่งต่องาน (Agent-to-Agent Handoff)**  
> **ผู้ส่ง (Upstream):** โปรเจกต์ `/Users/mac/shopee-ai-poster` (`Shopee Ads Command Center`, `dashboard.py`, commit `eec5374` บน branch `update-from-mac`)  
> **ผู้รับ (Downstream):** โปรเจกต์ `/Users/mac/AI-Video-Editor` บนเครื่อง MacBook Pro (`8 GB RAM`, `Intel Mac`, `macOS 14.7.6`)

---

## 1. เป้าหมายและภาพรวมการทำงานร่วมกัน

เจ้าของเพจ **"นายรีวิว แซ่ตั้ง"** ไม่ได้ถือสินค้าจริงถ่ายคลิปทุกชิ้น จึงเปลี่ยนแนวทางทำ Facebook Reels จากถ่ายวิดีโอสด เป็น **9:16 Motion Graphic Reel จากชุดภาพ Gallery สินค้า + รีวิวจริง + พากย์เสียงไทย + Sticky Notes / Floating Text + ตัวเลือก Avatar "นายรีวิว"**

Workflow ระหว่าง 2 โปรเจกต์เป็นดังนี้:
1. ฝั่ง **`shopee-ai-poster` (`dashboard.py` Tab 2)** ดึงรูป Gallery สินค้า 7–9 รูป + รูปผู้ซื้อจริง + รีวิวจุดเด่น/จุดสังเกต แล้วให้ Gemini สร้าง **Storyboard 5 ฉาก** (เลือกได้ว่าจะใส่หรือปิด Avatar และเลือกเป้าหมาย `organic` หรือ `ads`)
2. เมื่อผู้ใช้กดปุ่ม **"📤 ส่งเข้าโฟลเดอร์ AI-Video-Editor บน Mac ทันที"** ระบบจะส่งไฟล์ทั้งหมดมาวางไว้ที่:
   ```text
   /Users/mac/AI-Video-Editor/Incoming_Reels/<slug>/
   ```
3. ฝั่ง **`AI-Video-Editor` (งานของคุณบน Mac)** ต้องรับโฟลเดอร์ `Incoming_Reels/<slug>/` มาสร้างเสียงพากย์ (ElevenLabs TTS), สร้าง HTML/GSAP Motion Graphic 1080×1920 ผ่าน **HyperFrames**, เรนเดอร์เป็น `.mp4` ลง `/Users/mac/AI-Video-Editor/Exports/<slug>.mp4` และตรวจคุณภาพอัตโนมัติ

---

## 2. โครงสร้างไฟล์ขาเข้าที่ `AI-Video-Editor` จะได้รับ

ทุกครั้งที่ Dashboard กด Export จะเกิดโฟลเดอร์ย่อย 1 ชุด:
```text
/Users/mac/AI-Video-Editor/
├── assets/
│   └── avatar/                  <-- โฟลเดอร์เก็บไฟล์ Avatar "นายรีวิว" (ต้องเตรียมเพิ่มในฝั่ง Mac)
├── Incoming_Reels/
│   └── <slug>/
│       ├── storyboard.json      <-- ไฟล์หลักที่สคริปต์ฝั่ง Mac ต้องอ่าน
│       ├── script.txt           <-- สรุปบทพากย์ + Sticky Notes แบบอ่านง่าย
│       └── images/
│           ├── 01.jpg           <-- รูป Gallery สินค้า / รูปผู้ซื้อจริง (.jpg/.png/.webp)
│           ├── 02.jpg
│           └── ...
├── engines/
│   ├── hyperframes-lab/         <-- HyperFrames v0.10.36 (แนะนำเป็น Engine หลัก)
│   └── remotion-lab/            <-- Remotion v4.0.549
└── Exports/                     <-- ปลายทางไฟล์ .mp4 ที่เรนเดอร์เสร็จแล้ว
```

---

## 3. สเปกของไฟล์ `storyboard.json` (Contract ที่ตรงกับโค้ดจริง)

ไฟล์ `storyboard.json` ถูกสร้างโดย `api_studio_export_to_editor()` ใน `dashboard.py` มีโครงสร้างและคีย์ตามนี้ทุกประการ:

```json
{
  "created_at": "2026-12-20T03:30:00+00:00",
  "title": "ชื่อสินค้าจาก Shopee",
  "slug": "review-book-plod-nee-duay-ai",
  "item_id": "56622290185",
  "price_thb": 299.0,
  "affiliate_link": "https://s.shopee.co.th/...",
  "review_url": "https://review.bizxthai.com/review/...",
  "goal": "organic",
  "use_avatar": true,
  "avatar_dir_hint": "/Users/mac/AI-Video-Editor/assets/avatar",
  "downloaded_images": {
    "https://down-th.img.susercontent.com/file/...": "images/01.jpg"
  },
  "scenes": [
    {
      "scene": 1,
      "time_range": "0-3s",
      "purpose": "Hook หยุดนิ้ว / ตั้งคำถาม",
      "image_url": "https://down-th.img.susercontent.com/file/...",
      "local_image": "images/01.jpg",
      "motion_effect": "pop_bounce_card",
      "sticky_note": "ราคาหลักร้อย คุ้มจริงไหม?",
      "floating_text": "ยอดขาย 10,000+ ชิ้น",
      "avatar_pose": "pointing_top_right",
      "voiceover_th": "ใครกำลังมองหาของชิ้นนี้ ฟังข้อดีข้อเสียให้จบก่อนกดสั่งครับ"
    }
  ]
}
```

### กติกาการใช้แต่ละฟิลด์ใน `storyboard.json`

1. **`local_image` (สำคัญ):**
   - ใช้ `local_image` เป็นหลัก (อ้างอิงเทียบกับโฟลเดอร์ `Incoming_Reels/<slug>/`, เช่น `images/01.jpg`) เพราะ Dashboard ดาวน์โหลดรูปจาก Shopee CDN มาเก็บไว้ให้เรียบร้อยแล้ว
   - กรณีรูปใดดาวน์โหลดไม่สำเร็จ `local_image` จะเป็น `""` ให้ fallback ไปใช้ภาพอื่นใน `images/` หรือดาวน์โหลดจาก `image_url` ซ้ำแทน (ห้ามใส่ภาพพัง/กรอบว่างในวิดีโอ)

2. **`use_avatar` (`true` / `false`) และ `avatar_pose`:**
   - เมื่อ `"use_avatar": true`: ให้แสดง Layer ของ Avatar "นายรีวิว" ในเฟรม (เช่น มุมล่างขวา `right: 28px; bottom: 180px;` เหนือ Safe Margin และไม่บังซับไตเติล/Sticky Note) พร้อมใส่ Animation เบาๆ เช่น ลอยหายใจ (idle bobbing), เด้งเข้า (pop-in), หรือโยกชี้ตาม `avatar_pose`
   - ค่า `avatar_pose` ที่เป็นไปได้มี **5 ค่า** (+ 1 ค่าปิด):
     - `pointing_top_right` — ชี้ขึ้นไปทางป้าย Sticky Note / สินค้า
     - `thinking` — ทำท่าคิด/สงสัย (เหมาะกับ Hook หรือเทียบสเปก)
     - `thumbs_up` — ยกนิ้ว/มั่นใจ (เหมาะกับจุดเด่น/รีวิวดี)
     - `warning_hand` — ยกมือเตือน/เน้นข้อควรระวัง (เหมาะกับ Scene 4 จุดสังเกต 1–3 ดาว)
     - `wave_cta` — โบกมือชวนกดคอมเมนต์/ลิงก์ปักหมุด (Scene 5 CTA)
     - `none` — ไม่แสดง Avatar
   - **เมื่อ `"use_avatar": false`:**
     - **ห้าม** แสดง Avatar ในวิดีโอเด็ดขาด (`display: none` หรือไม่ Render DOM ของ Avatar)
     - ให้ขยายการ์ดรูปสินค้า + `sticky_note` + `floating_text` ให้ใหญ่เต็มพื้นที่กลางจอแทน

3. **`motion_effect` (5 ท่ามาตรฐานสำหรับภาพนิ่ง → Motion Graphic):**
   - `ken_burns_zoom_in`: ค่อยๆ ซูมเข้าช้าๆ (`scale(1.0) -> scale(1.12)`) + แพนเบาๆ
   - `pan_left_to_right`: แพนภาพจากซ้ายไปขวา (`translateX`) สำหรับโชว์ภาพรายละเอียด/หลายมุม
   - `pop_bounce_card`: การ์ดสินค้าเด้งหมุนองศาเล็กน้อยเข้ามาบนฉากหลังที่เบลอภาพเดียวกัน (เหมาะกับ Hook 3 วิแรก)
   - `split_compare`: แบ่งการ์ดบน-ล่าง หรือวางป้าย Badge เทียบ "จุดเด่น 👍 vs ข้อสังเกต ⚠️"
   - `cta_pulse`: ภาพสินค้าเด่น + การ์ดปักหมุด/ปุ่ม Callout กระพริบเบาๆ ดึงสายตา

4. **`goal` (`"organic"` vs `"ads"`):**
   - **`"organic"`**: คลิปเน้นปั้นผู้ติดตามบนเพจ "นายรีวิว" โทนเป็นกันเอง เรียลๆ ชวนคอมเมนต์พูดคุย **หลีกเลี่ยงกราฟิกขายของฮาร์ดเซลล์หรือราคาทับเต็มจอ** และ **ไม่ใส่ URL เว็บยาวๆ กลางจอ**
   - **`"ads"`**: คลิปสำหรับยิง Facebook Reels Ads ใช้โทนชัด คม อ่านง่ายใน 3 วิแรก เน้น CTA ให้กดปุ่ม "ดูรายละเอียด / ลิงก์ใต้คอมเมนต์" **ต้องปลอดภัยต่อนโยบาย Meta Ads (ห้ามใส่ข้อความเคลมรายได้/การันตีผลลัพธ์เกินจริง)**

5. **`sticky_note`, `floating_text`, และ `voiceover_th`:**
   - มีทั้งหมด **5 ฉาก** เสมอ (`Scene 1` = Hook 0–3s, `Scene 2` = จุดเด่น, `Scene 3` = รีวิว/สเปก, `Scene 4` = ข้อสังเกต/ข้อควรระวัง, `Scene 5` = สรุป + CTA)
   - `sticky_note`: วางบนกระดาษโน้ตแปะเทปใสสไตล์ของ `AI-Video-Editor` (`~34px` Prompt Font)
   - `floating_text`: วางเป็น Stamp/Badge เอียงมุม (`~36–38px`) หรือคำไฮไลต์ตัวเลข

---

## 4. สิ่งที่ Agent ใน `/Users/mac/AI-Video-Editor` ต้องสร้างและเตรียมเพิ่ม

### งานที่ 1: เตรียม Asset อวาตาร์ไว้ที่ `/Users/mac/AI-Video-Editor/assets/avatar/`
- เจ้าของโปรเจกต์มีภาพมาสคอตต้นฉบับอยู่บนเครื่อง Windows ที่ `f:\antigravity\aff_food\product-aff\` ได้แก่:
  - `mr_review_front_1.jpg`
  - `mr_review_lookup_1.jpg`
  - `mr_review_lookdown_1.jpg`
  - `mr_review_side_1.jpg`
  - `mr_review_back_1.jpg`
  - `mr_review_faceless_mascot_1789891771913.jpg`
  - คลิปวิดีโออ้างอิง: `mr_review_basket.mp4`, `naireview.fb.mp4`
- **Action สำหรับ Mac Agent:** เมื่อผู้ใช้นำไฟล์ภาพเข้า Mac แล้ว ให้จัดการไดคัทพื้นหลังให้โปร่งใส (เช่นใช้ Python `rembg` หรือเตรียมไฟล์ PNG พื้นหลังโปร่งใส) และตั้งชื่อแมปให้ตรงกับ `avatar_pose`:
  - `/Users/mac/AI-Video-Editor/assets/avatar/pointing_top_right.png`
  - `/Users/mac/AI-Video-Editor/assets/avatar/thinking.png`
  - `/Users/mac/AI-Video-Editor/assets/avatar/thumbs_up.png`
  - `/Users/mac/AI-Video-Editor/assets/avatar/warning_hand.png`
  - `/Users/mac/AI-Video-Editor/assets/avatar/wave_cta.png`
  - `/Users/mac/AI-Video-Editor/assets/avatar/default.png` (Fallback หากหาท่าเฉพาะไม่เจอ — และหากไม่มีไฟล์ใน `assets/avatar/` เลย สคริปต์ควรเตือนผู้ใช้หรือไม่พังแม้ `use_avatar=true`)

### งานที่ 2: สร้าง Pipeline Script แปลง `Incoming_Reels/<slug>/storyboard.json` → วิดีโอ `.mp4`
แนะนำให้สร้างสคริปต์ใหม่ (เช่น `/Users/mac/AI-Video-Editor/scripts/build_reel_from_storyboard.py`) ที่รับอาร์กิวเมนต์เป็นพาธโฟลเดอร์ `Incoming_Reels/<slug>` แล้วทำงาน 4 ขั้นตอนอัตโนมัติ:

1. **สร้างเสียงพากย์ภาษาไทยทีละฉาก (ElevenLabs TTS) + วัดความยาวจริง:**
   - อ่าน API Key จาก `/Users/mac/UncleSuperApp/config/evlab/api.txt` (คีย์เดิมที่ใช้งานอยู่บน Mac)
   - ยิง `voiceover_th` ของแต่ละฉาก (Scene 1–5) สร้างเป็น `audio_01.mp3 ... audio_05.mp3` (ตั้งค่า stability / similarity ให้เป็นธรรมชาติ, ภาษาไทยชัด, เลือก Voice ID ของช่องนายรีวิว หรือมีเสียงสำรอง edge-tts/Mac `say` กรณีโควตาหมด)
   - ใช้ `ffprobe` วัดความยาวจริง (วินาที) ของเสียงแต่ละฉาก + เผื่อ Padding ~0.25–0.35 วินาทีต่อฉาก → **นำความยาวเสียงจริงมากำหนด Duration ของแต่ละฉากใน Timeline** (ดีกว่าใช้เลข `0-3s` แบบ Hardcode เพื่อไม่ให้เสียงพูดโดนตัดจบ)
   - รวมไฟล์เสียงทั้งหมด + ใส่เพลงพื้นหลังเบาๆ (optional `-24dB`) แล้ว normalize ด้วย `ffmpeg -nostdin` (`loudnorm`) เป็นไฟล์ `assets/audio.m4a`
   - (Optional) สร้าง word-level / phrase-level timestamps สำหรับ Karaoke Captions ด้วย ElevenLabs Scribe / `faster-whisper` จากเสียงที่ Gen ออกมา หรือแบ่งจากคำใน `voiceover_th`

2. **สร้าง HyperFrames Composition (`1080×1920`, 30 fps):**
   - ใช้ Blueprint ของ `AI-Video-Editor` (`Prompt-Bold.ttf`, `Prompt-Medium.ttf`, `gsap.min.js` แบบ local ใน `assets/`)
   - จัด Layout แนวตั้ง `1080×1920` ที่มี:
     - **Backdrop:** ใช้ `local_image` ขยายเต็ม + `filter: blur(28px) brightness(0.45)` เพื่อให้ภาพสินค้าจัตุรัส (`1:1`) เต็มเฟรม `9:16` อย่างสวยงาม ไม่เป็นขอบดำ
     - **Main Product Card:** ใส่ `local_image` ขอบโค้ง `rounded` มีเงา + Motion ตาม `motion_effect` ของฉากนั้น (`ken_burns_zoom_in`, `pan_left_to_right`, `pop_bounce_card`, `split_compare`, `cta_pulse`)
     - **5-Tab Progress Bar ด้านบน** (Safe Zone `top >= 140px`): แสดงชื่อจุดเด่นสั้นๆ ของทั้ง 5 ฉาก และ highlight ฉากที่กำลังเล่นอยู่
     - **Taped Sticky Note (`sticky_note`) + Floating Stamp (`floating_text`)**: ตามสไตล์กระดาษโน้ตแปะเทปใสของ `AI-Video-Editor`
     - **Conditional Avatar Layer:** อ่านค่า `use_avatar` ใน `storyboard.json`
       - `true` → แสดง `<img src="avatar/<avatar_pose>.png">` มุมล่างขวา + GSAP spring/float animation
       - `false` → ซ่อน Avatar และจัดรูป/Sticky Note ให้อยู่กึ่งกลางสมดุลเต็มจอ
     - **Thai Subtitle / Karaoke Captions:** อยู่โซนล่างแต่พ้น UI ของ Facebook Reels (`bottom >= 260px`)
   - กฎบังคับของ HyperFrames บนเครื่องนี้:
     - ใส่ `data-composition-id` ให้ตรงกับทุก host ที่มี `data-composition-src`
     - **ห้าม** tween `visibility` บน `.clip` elements
     - รัน `hyperframes check --json` ก่อนเรนเดอร์ทุกครั้ง ต้องได้ `0 errors`

3. **เรนเดอร์ด้วยข้อจำกัด Resource ของ Mac (`8 GB Intel Mac`):**
   - **ต้อง** ใช้ PATH: `/Users/mac/.local/bin:/usr/local/bin:$PATH`
   - **ต้อง** ล็อก `--workers 1 --no-browser-gpu --fps 30` เพื่อไม่ให้ Web/Bot `UncleSuperApp` หรือ `shopee-ai-poster` ค้าง:
     ```bash
     PATH="/Users/mac/.local/bin:/usr/local/bin:$PATH" \
     /Users/mac/AI-Video-Editor/engines/hyperframes-lab/node_modules/.bin/hyperframes render \
       --fps 30 --workers 1 --no-browser-gpu \
       --output "/Users/mac/AI-Video-Editor/Exports/<slug>.mp4"
     ```
   - (ถ้าใช้ Remotion ต้องส่ง `--concurrency=1 --browser-executable="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"`)

4. **ตรวจสอบคุณภาพก่อนส่งงาน (QA Gates):**
   - เช็กไฟล์ปลายทาง `/Users/mac/AI-Video-Editor/Exports/<slug>.mp4` ด้วย `ffprobe`:
     - Resolution ต้องเป็น `1080x1920`
     - มีทั้ง Video stream (`30 fps`) และ Audio stream (`aac`) และ Duration ตรงกับเสียงรวม
   - แตกภาพตัวอย่าง 3–5 เฟรมด้วย `ffmpeg -nostdin` แล้วเปิดดูเพื่อยืนยันว่า:
     - ตัวหนังสือภาษาไทยสระไม่ลอย/ไม่ซ้อน, ไม่โดน UI ขอบบน-ขวา-ล่างของ Facebook Reels บัง
     - กรณี `use_avatar: true` ตัว Avatar ไม่บังข้อความบน Sticky Note และพื้นหลังโปร่งใสเรียบร้อย
     - กรณี `use_avatar: false` ไม่มีรูป Avatar โผล่มา

---

## 5. ข้อควรระวังและหลักเกณฑ์แบรนด์ ("นายรีวิว แซ่ตั้ง")

- **คำเรียกแทนตัว/ทีม:** ใช้ **"ผม"** (ในมุมนายรีวิว) หรือ **"พวกเรา"** ตาม Guideline ของ `AI-Video-Editor` ห้าม hardcode ชื่อแบรนด์สินค้าเป็นเจ้าของช่อง
- **สไตล์จริงใจ (Anti-Spam):** Scene 4 ต้องคง **จุดสังเกต/ข้อควรระวัง (จากรีวิว 1–3 ดาว หรือสเปกจริง)** ไว้ตาม `storyboard.json` เสมอ ห้ามตัดทิ้งให้เหลือแต่คำอวย เพื่อลดปัญหา Engagement 0 และสร้างคนกดติดตาม
- **ไม่รบกวนระบบอื่น:** Mac เครื่องนี้รัน `UncleSuperApp` และ `dashboard.py` (`shopee-ai-poster` พอร์ต `8080`) อยู่ตลอดเวลา ห้ามสั่ง `npm`/`chrome` แบบหลาย Worker พร้อมกันเด็ดขาด

---

## 6. Checklist สำหรับ Agent ฝั่ง `AI-Video-Editor` เมื่อเริ่มลงมือทำ

- [ ] ตรวจเช็ก `/Users/mac/AI-Video-Editor/assets/avatar/` ว่ามีไฟล์ `.png` พื้นหลังโปร่งใสสำหรับ `pointing_top_right`, `thinking`, `thumbs_up`, `warning_hand`, `wave_cta`, `default` แล้วหรือยัง (ถ้ายัง แจ้งหรือขอไฟล์มาสคอตจากผู้ใช้มาไดคัทลงโฟลเดอร์นี้)
- [ ] สร้าง/ทดสอบโมดูล ElevenLabs Thai TTS ที่อ่านคีย์จาก `/Users/mac/UncleSuperApp/config/evlab/api.txt` และคืนค่าระยะเวลาจริงของแต่ละฉาก
- [ ] สร้างสคริปต์ `/Users/mac/AI-Video-Editor/scripts/build_reel_from_storyboard.py` อ่าน `Incoming_Reels/<slug>/storyboard.json` สร้าง HyperFrames composition (`use_avatar` Toggle + `motion_effect` 5 ท่า + Sticky Notes + Subtitles)
- [ ] ทดสอบ End-to-End 1 รอบกับโฟลเดอร์ที่ส่งมาจาก Dashboard (`use_avatar=true` และ `use_avatar=false`), รัน `hyperframes check --json` → `0 errors`, เรนเดอร์ออก `Exports/<slug>.mp4`, ตรวจ `ffprobe` + ตรวจภาพเฟรมด้วย `ffmpeg -nostdin`
