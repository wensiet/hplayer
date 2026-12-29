// Looks at the frames of a video's tail for endcredits.py, with what macOS has built in.
//   endcredits <file> <from> <to> <step>    seconds; a negative <from> counts from the end, <to> 0 = the end
// Prints one JSON object per line: {"duration": s}, then for every frame {"t": s, "dark": share of
// near-black pixels, "text": [[x, y] centre of each line of text, 0..1]}.
import AVFoundation
import Foundation
import Vision

let args = CommandLine.arguments
guard args.count == 5, let from = Double(args[2]), let to = Double(args[3]), let step = Double(args[4]), step > 0 else { exit(2) }
let asset = AVURLAsset(url: URL(fileURLWithPath: args[1]))
let duration = CMTimeGetSeconds(asset.duration)
guard duration.isFinite, duration > 0 else { exit(1) }
print("{\"duration\": \(duration)}")

let frames = AVAssetImageGenerator(asset: asset)
frames.appliesPreferredTrackTransform = true
frames.maximumSize = CGSize(width: 960, height: 960)
frames.requestedTimeToleranceBefore = CMTime(seconds: step / 4, preferredTimescale: 600)
frames.requestedTimeToleranceAfter = CMTime(seconds: step / 4, preferredTimescale: 600)

var t = max(0, from < 0 ? duration + from : from)
let end = to > 0 ? min(to, duration) : duration
while t < end - 0.2 {
    autoreleasepool {
        guard let im = try? frames.copyCGImage(at: CMTime(seconds: t, preferredTimescale: 600), actualTime: nil) else { return }
        let w = 96, h = 54
        var px = [UInt8](repeating: 0, count: w * h)
        px.withUnsafeMutableBytes { buf in
            let c = CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w,
                              space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)
            c?.draw(im, in: CGRect(x: 0, y: 0, width: w, height: h))
        }
        let dark = Double(px.filter { $0 < 32 }.count) / Double(w * h)
        let ask = VNRecognizeTextRequest()   // the fast level cannot read every alphabet, but it finds the lines
        ask.recognitionLevel = .fast
        ask.usesLanguageCorrection = false
        try? VNImageRequestHandler(cgImage: im).perform([ask])
        let lines = (ask.results ?? []).filter { $0.confidence >= 0.3 && ($0.topCandidates(1).first?.string.count ?? 0) >= 3 }
        let text = lines.map { String(format: "[%.3f, %.3f]", $0.boundingBox.midX, $0.boundingBox.midY) }.joined(separator: ", ")
        print(String(format: "{\"t\": %.2f, \"dark\": %.3f, \"text\": [", t, dark) + text + "]}")
    }
    t += step
}
