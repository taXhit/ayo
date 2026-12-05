import AppKit

// Renders the AYO! app icon: green "AYO!" in Atomic Marker on the near-black tile.
// usage: make_icon <output.iconset dir> [font postscript name]

let outDir = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "AYO.iconset"
let fontName = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "AtomicMarker"
let green = NSColor(srgbRed: 0x6a / 255.0, green: 0xc3 / 255.0, blue: 0x45 / 255.0, alpha: 1)
let black = NSColor(srgbRed: 0x18 / 255.0, green: 0x18 / 255.0, blue: 0x18 / 255.0, alpha: 1)

func draw(px: CGFloat) {
    let inset = px * 0.10                         // macOS icon grid margin
    let tile = NSRect(x: inset, y: inset, width: px - 2 * inset, height: px - 2 * inset)
    let radius = tile.width * 0.225
    black.setFill()
    NSBezierPath(roundedRect: tile, xRadius: radius, yRadius: radius).fill()

    let font = NSFont(name: fontName, size: px * 0.40) ?? NSFont.boldSystemFont(ofSize: px * 0.40)
    let text = NSAttributedString(string: "AYO!", attributes: [.font: font, .foregroundColor: green])
    let bounds = text.boundingRect(with: NSSize(width: px, height: px), options: [.usesLineFragmentOrigin])
    // Center on the glyph box rather than the line box so the wordmark sits optically centered.
    let origin = NSPoint(x: tile.midX - bounds.width / 2 - bounds.minX,
                         y: tile.midY - bounds.height / 2 - bounds.minY)
    text.draw(at: origin)
}

func png(px: Int) -> Data {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                               colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    draw(px: CGFloat(px))
    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

try? FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)
let sizes: [(String, Int)] = [
    ("icon_16x16", 16), ("icon_16x16@2x", 32), ("icon_32x32", 32), ("icon_32x32@2x", 64),
    ("icon_128x128", 128), ("icon_128x128@2x", 256), ("icon_256x256", 256), ("icon_256x256@2x", 512),
    ("icon_512x512", 512), ("icon_512x512@2x", 1024),
]
for (name, px) in sizes {
    try! png(px: px).write(to: URL(fileURLWithPath: "\(outDir)/\(name).png"))
}
print("wrote \(sizes.count) icons to \(outDir) using font \(NSFont(name: fontName, size: 10)?.fontName ?? "FALLBACK")")
