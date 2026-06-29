"""
Lightweight ANSI image renderer using Pillow and Rich.
Renders full-color image thumbnails inside terminal layout panels.
"""

import os
from PIL import Image
from rich.text import Text

def render_image_to_ansi(image_path: str, max_width: int = 35) -> Text:
    """Read an image file and resize/convert it to ANSI unicode blocks for terminal rendering."""
    if not os.path.exists(image_path):
        return Text(f"Image not found at: {image_path}", style="red")
        
    try:
        img = Image.open(image_path)
        img = img.convert("RGB")
        
        # Keep aspect ratio (standard fonts are roughly twice as tall as they are wide)
        width, height = img.size
        aspect_ratio = height / width
        new_width = max_width
        new_height = int(new_width * aspect_ratio * 0.48)
        
        if new_height < 2:
            new_height = 2
        # Ensure even height for half-block pairing
        if new_height % 2 != 0:
            new_height += 1
            
        img = img.resize((new_width, new_height), Image.Resampling.BILINEAR)
        
        text = Text()
        # Step through 2 pixels vertically at a time (top pixel is foreground, bottom is background)
        for y in range(0, new_height, 2):
            for x in range(new_width):
                r1, g1, b1 = img.getpixel((x, y))
                if y + 1 < new_height:
                    r2, g2, b2 = img.getpixel((x, y + 1))
                else:
                    r2, g2, b2 = 0, 0, 0
                    
                # Unicode upper half block '▀'
                text.append("▀", style=f"color(#{r1:02x}{g1:02x}{b1:02x}) on color(#{r2:02x}{g2:02x}{b2:02x})")
            text.append("\n")
            
        return text
    except Exception as e:
        return Text(f"Failed to render preview: {e}", style="dim red")
