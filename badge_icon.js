// Copyright 2026 yangchenghan2515
// SPDX-License-Identifier: Apache-2.0
// osascript -l JavaScript badge_icon.js <source .icns> <letter> <hex color> <out .png> [<app to set icon on>]
// Draws the source icon with a round letter badge in the lower right; optionally sets it as the
// Finder custom icon of an app bundle (NSWorkspace setIcon:forFile:options:).
ObjC.import('AppKit');
function run(argv) {
  const [src, letter, hex, out, target] = argv;
  const size = 1024;
  const base = $.NSImage.alloc.initWithContentsOfFile(src);
  if (!base || base.isNil()) throw new Error('cannot read ' + src);
  const img = $.NSImage.alloc.initWithSize($.NSMakeSize(size, size));
  img.lockFocus;
  base.drawInRectFromRectOperationFraction($.NSMakeRect(0, 0, size, size), $.NSZeroRect, $.NSCompositingOperationSourceOver, 1.0);
  const r = parseInt(hex.slice(0, 2), 16) / 255, g = parseInt(hex.slice(2, 4), 16) / 255, b = parseInt(hex.slice(4, 6), 16) / 255;
  const d = 440, x = size - d - 40, y = 40;
  const circle = $.NSBezierPath.bezierPathWithOvalInRect($.NSMakeRect(x, y, d, d));
  $.NSColor.whiteColor.setFill; circle.fill;
  const inner = $.NSBezierPath.bezierPathWithOvalInRect($.NSMakeRect(x + 22, y + 22, d - 44, d - 44));
  $.NSColor.colorWithSRGBRedGreenBlueAlpha(r, g, b, 1).setFill; inner.fill;
  const font = $.NSFont.boldSystemFontOfSize(300);
  const attrs = $.NSDictionary.dictionaryWithObjectsForKeys(
    $([font, $.NSColor.whiteColor]), $([$.NSFontAttributeName, $.NSForegroundColorAttributeName]));
  const s = $.NSString.alloc.initWithString(letter);
  const ts = s.sizeWithAttributes(attrs);
  s.drawAtPointWithAttributes($.NSMakePoint(x + (d - ts.width) / 2, y + (d - ts.height) / 2), attrs);
  img.unlockFocus;
  const rep = $.NSBitmapImageRep.imageRepWithData(img.TIFFRepresentation);
  const png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  if (!png.writeToFileAtomically(out, true)) throw new Error('cannot write ' + out);
  if (target) {
    const ok = $.NSWorkspace.sharedWorkspace.setIconForFileOptions(img, target, 0);
    if (!ok) throw new Error('setIcon failed for ' + target);
  }
  return 'ok';
}
