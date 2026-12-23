// Print the text visible in a video's sampled frames, or in an image, as JSON lines.
// Usage: swift read_screen_text.swift <media> <seconds-between-frames>
// Each line is {"t": <seconds or null for an image>, "lines": [<text>, ...]}, read
// on-device with the Vision framework. Frames with no text still print, with [].

import AVFoundation
import Foundation
import ImageIO
import Vision

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

func recognize(_ image: CGImage) throws -> [String] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    try VNImageRequestHandler(cgImage: image).perform([request])
    let found = (request.results ?? []).sorted {
        // Vision's origin is bottom-left, so a larger y is higher on screen.
        abs($0.boundingBox.midY - $1.boundingBox.midY) > 0.01
            ? $0.boundingBox.midY > $1.boundingBox.midY
            : $0.boundingBox.minX < $1.boundingBox.minX
    }
    return found.compactMap { $0.topCandidates(1).first?.string }
}

func emit(seconds: Double?, lines: [String]) throws {
    let record: [String: Any] = ["t": seconds ?? NSNull(), "lines": lines]
    let data = try JSONSerialization.data(withJSONObject: record, options: [.sortedKeys])
    print(String(decoding: data, as: UTF8.self))
}

func frameGenerator(_ asset: AVAsset, interval: Double) -> AVAssetImageGenerator {
    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    let tolerance = CMTime(seconds: interval / 2, preferredTimescale: 600)
    generator.requestedTimeToleranceBefore = tolerance
    generator.requestedTimeToleranceAfter = tolerance
    return generator
}

func readVideo(_ asset: AVAsset, track: AVAssetTrack, interval: Double) async throws {
    let end = try await track.load(.timeRange).end.seconds
    var generator = frameGenerator(asset, interval: interval)
    var seconds = 0.0
    while seconds < end {
        let time = CMTime(seconds: seconds, preferredTimescale: 600)
        let frame: CGImage
        do {
            frame = try await generator.image(at: time).image
        } catch {
            // A generator that has decoded many frames can refuse a frame that a new
            // one returns, so retry once before treating the frame as unreadable.
            generator = frameGenerator(asset, interval: interval)
            frame = try await generator.image(at: time).image
        }
        try emit(seconds: seconds, lines: try recognize(frame))
        seconds += interval
    }
}

guard CommandLine.arguments.count == 3, let interval = Double(CommandLine.arguments[2]),
    interval > 0
else {
    fail("usage: swift read_screen_text.swift <media> <seconds-between-frames>", code: 2)
}
let url = URL(fileURLWithPath: CommandLine.arguments[1])
let asset = AVURLAsset(url: url)

do {
    if let track = try? await asset.loadTracks(withMediaType: .video).first {
        try await readVideo(asset, track: track, interval: interval)
    } else if let source = CGImageSourceCreateWithURL(url as CFURL, nil),
        let image = CGImageSourceCreateImageAtIndex(source, 0, nil)
    {
        try emit(seconds: nil, lines: try recognize(image))
    } else {
        fail("\(url.path) is neither a readable video nor a readable image", code: 4)
    }
} catch {
    fail("could not read \(url.lastPathComponent): \(error.localizedDescription)", code: 5)
}
