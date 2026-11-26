# Media preflight

Two offline command-line tools for people managing more than one publishing channel. Both use Python 3.9 or newer. The media checker invokes an installed FFmpeg and FFprobe. The retention calculator uses only the Python standard library.

## Check a release batch

In the private catalog, list the exact destination IDs, approved master checksums, media paths, and any previously verified public, private, unlisted or scheduled placements. Each clip can appear once per destination. Keep this catalog with the operator, separate from the source code.

```sh
python3 preflight.py /path/to/catalog.json --report /path/to/result.json --html /path/to/result.html
```

A minimal catalog is shown below. Replace the placeholder digest with the output of `shasum -a 256 clip.mp4` or `sha256sum clip.mp4`. Paths are relative to the catalog. Use the real channel ID in place of the example.

```json
{
  "version": 1,
  "channels": {"example-channel": "Example Studio"},
  "clips": [{
    "id": "first-cut", "title": "First Cut", "brand": "Example Studio",
    "channel": "example-channel", "path": "clip.mp4", "layout": "portrait",
    "sha256": "replace-with-the-64-character-digest-of-your-approved-master"
  }],
  "receipts": []
}
```

After verifying a placement, include its `asset_id`, `channel`, `sha256`, `url` and `visibility` in the receipts array. Keep the URL and status of a previously uploaded private or scheduled version so the next operator can resume it. Supply `--ffmpeg` and `--ffprobe` to use specific installed binaries. The default search checks PATH and the standard Streamlabs Desktop install on macOS.

The first pass hashes and decodes the media, checks the displayed orientation, looks for missing or quiet audio and checks the timing of audio relative to picture. The checker samples quiet intervals near 10%, 50% and 90%. A quiet interval calls for a listen and can be an intentional edit. A full decode establishes that the streams can be read. The operator still reviews the story, framing, captions, rights, and the actual destination’s scheduled and published items. A receipt is an operator-supplied observation of a particular channel at a particular time.

SQLite retains checks by master digest, decoder build and rule version. File identity, size, and nanosecond change and modification times support repeat checks. New edits get a new checksum. Place caches on a trusted local filesystem. An HTML report is a static private snapshot. These tools never connect to an account or submit a post.

The exit status is 0 for a clean batch, 1 when an item needs attention and 2 for a configuration or command failure.

## Compare watch-time evidence

```sh
python3 retention.py /path/to/study.json
python3 -B test_retention.py --example | python3 -B retention.py -
```

Register two cuts before release and specify the timing tolerance in advance. Save actual publication and observation times, source locators, native plays, average watch seconds, exposure and metric definitions. The module docstring describes the JSON fields. A declared 24-hour reading is descriptive. At 72 hours the calculator checks matched durations, comparable platform-specific observations, sample sizes and agreement across two platforms. It preserves native replay-inclusive values above 100%. An inconclusive result means more evidence is needed. A repeat candidate justifies another experiment. The calculator does not estimate causal effects or predict views.

## Verify locally

```sh
python3 -B -m unittest discover -v
```

The tests use synthetic assets and observations. No credentials, cloud service, model training or API budget are required to run the tools.
