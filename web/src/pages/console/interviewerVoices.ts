/**
 * Interviewer voices offered in the requisition builder. Keys match
 * backend/app/domain/voices.py, which holds the ElevenLabs ids; each sample is a
 * recording of that voice at public/voices/<key>.mp3.
 */

export type VoiceKey = 'tia' | 'mayur' | 'rahul' | 'ranbir' | 'alisha';

export const DEFAULT_VOICE: VoiceKey = 'rahul';

export const INTERVIEWER_VOICES: { value: VoiceKey; name: string; description: string }[] = [
  { value: 'tia', name: 'Tia Mirza', description: 'Crisp and commanding' },
  { value: 'mayur', name: 'Mayur', description: 'Calm and professional' },
  { value: 'rahul', name: 'Rahul S', description: 'Natural and conversational' },
  { value: 'ranbir', name: 'Ranbir', description: 'Warm and friendly' },
  { value: 'alisha', name: 'Alisha', description: 'Gentle and soothing' },
];

export const voiceSampleUrl = (key: VoiceKey) => `/voices/${key}.mp3`;
