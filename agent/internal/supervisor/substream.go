package supervisor

import "regexp"

// Live-view quality. Grids and phones ask for the sub-stream; full screen
// asks for the main stream.
const (
	QualityMain = "main"
	QualitySub  = "sub"
)

func streamKey(cameraID, quality string) string {
	if quality == QualitySub {
		return cameraID + "#sub"
	}
	return cameraID
}

// Same rules as agent/pipeline/stream_ingest.py substream_url; keep in step.
var substreamRules = []struct {
	re   *regexp.Regexp
	repl string
}{
	// Hikvision / HiLook / many OEMs: channel 101 = main, 102 = sub.
	{regexp.MustCompile(`(/Streaming/[Cc]hannels/\d*?)01($|[/?])`), "${1}02${2}"},
	// Dahua / CP Plus / Amcrest / Lorex: subtype=0 main, subtype=1 sub.
	{regexp.MustCompile(`([?&]subtype=)0($|&)`), "${1}1${2}"},
	// Uniview: /media/video1 main, /media/video2 sub.
	{regexp.MustCompile(`(/media/video)1($|[/?])`), "${1}2${2}"},
}

// SubstreamURL guesses the NVR's low-resolution sub-stream for a main-stream
// RTSP URL, or returns "" when the pattern isn't recognised.
func SubstreamURL(mainURL string) string {
	for _, r := range substreamRules {
		if loc := r.re.FindStringIndex(mainURL); loc != nil {
			guess := mainURL[:loc[0]] + r.re.ReplaceAllString(mainURL[loc[0]:loc[1]], r.repl) + mainURL[loc[1]:]
			if guess != mainURL {
				return guess
			}
		}
	}
	return ""
}
