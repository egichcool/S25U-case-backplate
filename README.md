# HueForge → Samsung Galaxy S25 Ultra Case Cutter

Tools and CAD templates for trimming any HueForge model to fit a Samsung Galaxy S25 Ultra case. The geometry was reverse-engineered from [`Wave_Backplate_Case.stl`](https://makerworld.com/ru/models/3609838-samsung-s25-ultra-japanese-case).

> 🤖 **This project was created with the help of AI.**

## 📦 STL Models

All required STL files are available on Google Drive:

👉 **[Download STL models](https://drive.google.com/drive/folders/1M1zVgFsZWjNNm3wHehIl67btfVy6LM0I?usp=sharing)**

## 🚀 Usage

### 1. Web studio

```bash
pip install -r requirements.txt
python server.py
```

Then open `http://localhost:8000`.

### 2. Bambu Studio / OrcaSlicer

Use the ready-made templates from `templates/`. No Python is needed.

### 3. Command line

```bash
python cut_hueforge.py my_artwork.stl -o my_artwork_s25u.stl --fit cover
```

## ⚠️ Important

Never scale the **Z** axis of a HueForge model. Keep `Scale Z = 100%`, or the colors will shift.

## 📁 Templates

- `S25U_Base_Flange_1.84mm.stl`: locking base plate.
- `S25U_Negative_Cutter_Mask.stl`: negative part for slicers.
- `S25U_Positive_Intersect_Mask.stl`: mask for boolean intersection.
- `S25U_Window_Guide_75x160.2mm.svg`: 1:1 framing guide.

## Linence

Anyone is free to use of modify any project files and stl models available at the link above
