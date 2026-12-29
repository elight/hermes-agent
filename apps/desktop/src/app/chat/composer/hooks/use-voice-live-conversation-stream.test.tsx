// @vitest-environment jsdom
import type { GatewayEvent, GatewayEventName } from '@hermes/shared'
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { renderMessageStream } from '@/app/session/hooks/use-message-stream/test-harness'
import { collectUnspokenTurnSpeech } from '@/lib/chat-messages'
import { clearSpokenRepliesForTests, markAssistantIdSpoken, resolveSpokenReply } from '@/lib/spoken-reply'
import type { VoiceLiveHandlers } from '@/lib/voice-live'

import { useVoiceLiveConversation } from './use-voice-live-conversation'

const transport = vi.hoisted(() => ({
  handlers: [] as VoiceLiveHandlers[],
  spoken: [] as string[],
  think: [] as string[]
}))

vi.mock('@/lib/voice-live', async importOriginal => {
  const actual = (await importOriginal()) as Record<string, unknown>

  return {
    ...actual,
    VoiceLiveSession: class {
      close = vi.fn()
      instruct = vi.fn()
      setMuted = vi.fn()

      speak = (_delegationId: null | string, content: string) => {
        transport.spoken.push(content)
      }

      think = (_delegationId: null | string, content: string) => {
        transport.think.push(content)
      }

      constructor(handlers: VoiceLiveHandlers) {
        transport.handlers.push(handlers)
      }

      async start(): Promise<void> {}
    }
  }
})

const SID = 's1'

type Frame = [GatewayEventName, Record<string, unknown>]

beforeEach(() => {
  vi.useFakeTimers()
  transport.handlers.length = 0
  transport.spoken.length = 0
  transport.think.length = 0
  clearSpokenRepliesForTests()
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

async function play(frames: Frame[]) {
  const stream = renderMessageStream(SID)
  let busy = false
  let spokenBeforeComplete: string[] = []
  const messages = () => stream.state().messages

  const hook = renderHook(
    ({ busy: running }: { busy: boolean }) =>
      useVoiceLiveConversation({
        busy: running,
        enabled: true,
        onSubmit: vi.fn(),
        seedHistory: () => [],
        consumePendingResponse: () => {
          const last = messages().findLast(message => message.role === 'assistant' && !message.hidden)

          if (last) {
            markAssistantIdSpoken(SID, messages(), last.id)
          }
        },
        pendingResponse: () => {
          const id = resolveSpokenReply(SID, messages())?.id ?? null

          return collectUnspokenTurnSpeech(messages(), id, { answerOnly: true, turnRunning: running })
        }
      }),
    { initialProps: { busy } }
  )

  await act(async () => {
    await hook.result.current.start()
  })

  const handlers = transport.handlers.at(-1)

  if (!handlers) {
    throw new Error('live voice session was not constructed')
  }

  act(() => {
    handlers.onDelegation('d1', [{ speaker: 'user', text: 'go', startMs: 0, endMs: 1000 }])
  })

  for (const [type, payload] of frames) {
    if (type === 'message.complete') {
      spokenBeforeComplete = [...transport.spoken]
    }

    act(() => {
      stream.handleEvent({ payload, session_id: SID, type } as GatewayEvent)
    })

    if (type === 'message.start') {
      busy = true
    }

    if (type === 'message.complete') {
      busy = false
    }

    act(() => {
      hook.rerender({ busy })
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600)
    })
  }

  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000)
  })

  return { spoken: [...transport.spoken], spokenBeforeComplete }
}

const D = (text: string): Frame => ['message.delta', { text }]
const I = (text: string): Frame => ['message.interim', { text, already_streamed: true }]
const R = (text: string): Frame => ['reasoning.delta', { text }]
const TS: Frame = ['tool.start', { tool_id: 'c1', name: 'read_file', args: {} }]
const TC: Frame = ['tool.complete', { tool_id: 'c1', name: 'read_file', args: {}, result: 'ok' }]
const C = (text: string): Frame => ['message.complete', { text }]
const S: Frame = ['message.start', {}]
const N1 = 'I will check the task list.'
const N2 = 'Let me check the files. I will read two of them.'
const A = 'You have seven tasks. Two are urgent. The rest can wait. Start with billing.'
const SHORT = 'All seven are open.'
const SPLIT = 'You have seven open tasks.'
const INTERIM_PREFIX = 'You have seven tasks. Two are urgent.'
const INTERIM_SUFFIX = ' The rest can wait. Start with billing.'
const SHORT_INTERIM_PREFIX = 'You have seven tasks.'
const LONG_INTERIM_SUFFIX = ' Two are urgent. The rest can wait. Start with billing.'
const REPORT_PREFIX = 'The report is '
const REPORT_SUFFIX = 'Read the guide. Start with installation.'
const REPORT_ANSWER = `${REPORT_PREFIX}${REPORT_SUFFIX}`
const SPACED_ANSWER = 'All seven are open. Two are urgent.'
const noteOrAnswer = (note: string, answer: string) => [answer, `${note} ${answer}`]

const cases: Record<string, { frames: Frame[]; wants: string[]; wantBeforeComplete?: string }> = {
  'control: no tool, long answer': { frames: [S, D(A), C(A)], wants: [A] },
  'control: no tool, short answer': { frames: [S, D(SHORT), C(SHORT)], wants: [SHORT] },
  'one-sentence note sealed, then long answer': {
    frames: [S, D(N1), I(N1), TS, TC, D(A.slice(0, 50)), D(A.slice(50)), C(A)],
    wants: [A]
  },
  'one-sentence note sealed, then short answer': {
    frames: [S, D(N1), I(N1), TS, TC, D(SHORT), C(SHORT)],
    wants: [SHORT]
  },
  'two-sentence note sealed, then answer': {
    frames: [S, D(N2), I(N2), TS, TC, D(A), C(A)],
    wants: noteOrAnswer(N2, A)
  },
  'sealed note then answer without tool': { frames: [S, D(N1), I(N1), D(A), C(A)], wants: [A] },
  'reasoning between answer fragments': {
    frames: [S, D('You have seven'), R('thinking'), D(' open tasks.'), C(SPLIT)],
    wants: [SPLIT]
  },
  'interim answer fragments without tool': {
    frames: [S, D('You have seven'), I('You have seven'), D(' open tasks.'), C(SPLIT)],
    wants: [SPLIT]
  },
  'interim long answer fragments without tool': {
    frames: [S, D(A.slice(0, 50)), I(A.slice(0, 50)), D(A.slice(50)), C(A)],
    wants: [A]
  },
  'interim answer fragments ending at a sentence boundary': {
    frames: [S, D(INTERIM_PREFIX), I(INTERIM_PREFIX), D(INTERIM_SUFFIX), C(A)],
    wants: [A]
  },
  'short interim prefix with longer continuation': {
    frames: [S, D(SHORT_INTERIM_PREFIX), I(SHORT_INTERIM_PREFIX), D(LONG_INTERIM_SUFFIX), C(A)],
    wants: [A]
  },
  'uppercase continuation after interim': {
    frames: [S, D(REPORT_PREFIX), I(REPORT_PREFIX), D(REPORT_SUFFIX), C(REPORT_ANSWER)],
    wants: [REPORT_ANSWER]
  },
  'ambiguous spaced answer after punctuated note waits for settle': {
    frames: [S, D(N1), I(N1), D(` ${SPACED_ANSWER}`), C(SPACED_ANSWER)],
    wants: [SPACED_ANSWER],
    wantBeforeComplete: ''
  },
  'clear tool boundary with spaced answer': {
    frames: [S, D(N1), I(N1), TS, TC, D(` ${SPACED_ANSWER}`), C(SPACED_ANSWER)],
    wants: [SPACED_ANSWER],
    wantBeforeComplete: 'All seven are open.'
  },
  'interim frames off, one-sentence note, answer': { frames: [S, D(N1), TS, TC, D(A), C(A)], wants: [A] },
  'interim frames off, one-sentence note, short answer': {
    frames: [S, D(N1), TS, TC, D(SHORT), C(SHORT)],
    wants: [SHORT]
  },
  'interim frames off, two-sentence note, short answer': {
    frames: [S, D(N2), TS, TC, D(SHORT), C(SHORT)],
    wants: noteOrAnswer(N2, SHORT)
  },
  'interim frames off, two-sentence note, long answer': {
    frames: [S, D(N2), TS, TC, D(A), C(A)],
    wants: noteOrAnswer(N2, A)
  },
  'note only with interim frame': { frames: [S, D(N1), I(N1), C(N1)], wants: [N1] },
  'note only without interim frame': { frames: [S, D(N1), C(N1)], wants: [N1] },
  'note before a tool with no answer': { frames: [S, D(N1), TS, TC, C('')], wants: [N1] },
  'long note only': { frames: [S, D(N2), I(N2), C(N2)], wants: [N2] }
}

describe('useVoiceLiveConversation streamed answers', () => {
  for (const [name, testCase] of Object.entries(cases)) {
    it(name, async () => {
      const { spoken, spokenBeforeComplete } = await play(testCase.frames)
      // The hook may split one answer at sentence boundaries. Joining the raw
      // arguments must reproduce the exact spoken text, including spaces.
      const actual = spoken.join('')

      expect(testCase.wants).toContain(actual)

      if (testCase.wantBeforeComplete !== undefined) {
        expect(spokenBeforeComplete.join('')).toBe(testCase.wantBeforeComplete)
      }
    })
  }
})
