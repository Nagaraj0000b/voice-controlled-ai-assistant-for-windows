# Computer-use benchmark results

The comparison below used the same Windows machine, local Friends review fixture, 30 measured warm-browser trials, and an independently checked final application state. The baseline was `b2636d7`, before the Skydive-inspired changes.

| Metric | Baseline | Improved executor |
| --- | ---: | ---: |
| Correct final states | 30/30 | 30/30 |
| Median task time | 1,057.56 ms | 542.46 ms |
| 95th-percentile task time | 1,229.87 ms | 641.51 ms |
| Median DOM observation | 143.0 ms | 34.5 ms |
| 95th-percentile DOM observation | 231.5 ms | 68.7 ms |

Median task time improved by 48.7% and median observation time by 75.9%. The fixture checks the exact person, 10-minute selection, review state, and absence of submission. The geometry baseline also passed 1,000/1,000 seeded points and 30/30 raster-ink replays.

Voice approval passed 144 phrase checks. The installed Windows recognizer also recognized generated approval and denial audio and rejected a generated negation. Real user microphone recognition remains subject to microphone quality and speech recognition accuracy.

The current application preserves independent browser input, direct UI Automation for supported native controls, explicit spoken approval, and cooperative fallback for Windows controls requiring foreground input. Smart crop and click zoom must use the same physical viewport for perception, action, policy, and verification.

Run the local browser benchmark with `backend\.venv\Scripts\python.exe bench\run.py --suite browser --desktop --trials 30` from the project root. The fixture measures local execution and grounding. It does not include Gemini inference latency, and no live Gemini credentials were available for a provider benchmark during this comparison. General desktop accuracy and parity with Skydive require further live task measurements.
