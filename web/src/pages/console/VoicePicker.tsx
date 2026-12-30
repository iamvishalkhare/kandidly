/** Interviewer voice cards: pick one, or play a short sample of each. */

import { useEffect, useRef, useState } from 'react';
import { Play, Square } from 'lucide-react';
import { useToast } from '../../components/ui';
import { cn } from '../../lib/utils';
import { INTERVIEWER_VOICES, voiceSampleUrl, type VoiceKey } from './interviewerVoices';

export default function VoicePicker({
  value,
  onChange,
}: {
  value: VoiceKey;
  onChange: (voice: VoiceKey) => void;
}) {
  const { toast } = useToast();
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playing, setPlaying] = useState<VoiceKey | null>(null);

  const stop = () => {
    audioRef.current?.pause();
    audioRef.current = null;
    setPlaying(null);
  };

  useEffect(() => () => audioRef.current?.pause(), []);

  const toggleSample = (key: VoiceKey) => {
    const wasPlaying = playing === key;
    stop();
    if (wasPlaying) return;
    const audio = new Audio(voiceSampleUrl(key));
    audioRef.current = audio;
    setPlaying(key);
    audio.onended = () => {
      if (audioRef.current === audio) stop();
    };
    audio.play().catch(() => {
      // Also rejects when another sample replaced this one before it started.
      if (audioRef.current !== audio) return;
      stop();
      toast("Couldn't play the sample. Please try again.", 'error');
    });
  };

  return (
    <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-5 gap-px bg-outline-variant border border-outline-variant">
      {INTERVIEWER_VOICES.map(voice => {
        const active = value === voice.value;
        const isPlaying = playing === voice.value;
        return (
          <div key={voice.value} className="flex flex-col bg-surface">
            <button
              type="button"
              aria-pressed={active}
              onClick={() => onChange(voice.value)}
              className={cn(
                'flex flex-1 items-start gap-3 p-3 transition-colors duration-150 text-left',
                active ? 'bg-primary-container/10' : 'hover:bg-surface-container',
              )}
            >
              <span
                className={cn(
                  'size-5 border shrink-0 flex items-center justify-center mt-0.5',
                  active ? 'bg-primary-container border-primary-container' : 'border-outline-variant',
                )}
              >
                {active && <span className="size-2 bg-on-primary" />}
              </span>
              <span className="flex flex-col gap-1.5">
                <span className={cn('label-mono uppercase', active ? 'text-primary-fixed-dim' : 'text-on-surface')}>
                  {voice.name}
                </span>
                <span className="text-body-md text-on-surface-variant normal-case">
                  {voice.description}
                </span>
              </span>
            </button>
            <button
              type="button"
              aria-label={`${isPlaying ? 'Stop' : 'Play'} ${voice.name} sample`}
              onClick={() => toggleSample(voice.value)}
              className={cn(
                'flex items-center gap-2 px-3 h-11 border-t border-outline-variant label-mono transition-colors duration-150 hover:bg-surface-container',
                isPlaying ? 'text-primary-fixed-dim' : 'text-on-surface-variant',
              )}
            >
              {isPlaying ? <Square className="size-3.5" /> : <Play className="size-3.5" />}
              {isPlaying ? 'Stop' : 'Play sample'}
            </button>
          </div>
        );
      })}
    </div>
  );
}
