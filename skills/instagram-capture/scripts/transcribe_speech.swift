// Print an on-device transcript of a WAV file's speech using macOS SpeechTranscriber.
// Usage: swift transcribe_speech.swift <audio.wav> <locale>
// Exit 3 when the locale's speech assets are not installed; nothing is downloaded here.

import AVFoundation
import Foundation
import Speech

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

guard CommandLine.arguments.count == 3 else {
    fail("usage: swift transcribe_speech.swift <audio.wav> <locale>", code: 2)
}
let audio = URL(fileURLWithPath: CommandLine.arguments[1])
let locale = Locale(identifier: CommandLine.arguments[2])
let transcriber = SpeechTranscriber(locale: locale, preset: .transcription)

if try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) != nil {
    let installed = await SpeechTranscriber.installedLocales.map { $0.identifier(.bcp47) }.sorted()
    fail(
        "speech assets for \(CommandLine.arguments[2]) are not installed; installed: \(installed). "
            + "Add the language under System Settings > Keyboard > Dictation, then retry.",
        code: 3)
}

let analyzer = SpeechAnalyzer(modules: [transcriber])
let file = try AVAudioFile(forReading: audio)
async let transcript = transcriber.results.reduce(into: "") { $0 += String($1.text.characters) }
if let last = try await analyzer.analyzeSequence(from: file) {
    try await analyzer.finalizeAndFinish(through: last)
} else {
    await analyzer.cancelAndFinishNow()
}
print(try await transcript)
