import { describe, expect, it } from 'vitest'

import { collectUnspokenTurnSpeech, toChatMessages } from './chat-messages'
import type { ChatMessage } from './chat-messages'

describe('live voice answer selection', () => {
  it('hands only the answer after the tool call to live voice', () => {
    const messages = toChatMessages([
      { role: 'user', content: 'List the open tasks.', timestamp: 1 },
      {
        role: 'assistant',
        content: 'I will check the task list first.',
        timestamp: 2,
        tool_calls: [{ id: 'tc', function: { name: 'read_file', arguments: '{}' } }]
      },
      { role: 'tool', tool_call_id: 'tc', content: 'ok', timestamp: 3 },
      { role: 'assistant', content: 'You have seven open tasks.', timestamp: 4 }
    ])

    const selected = collectUnspokenTurnSpeech(messages, null, { answerOnly: true })

    expect(selected?.text).toBe('You have seven open tasks.')
  })

  it('holds a working note before the first tool call while the turn is running', () => {
    const messages = [
      {
        id: 'live-note',
        role: 'assistant',
        parts: [{ type: 'text', text: 'I will check the task list first.' }],
        pending: true
      }
    ] as unknown as ChatMessage[]

    const selected = collectUnspokenTurnSpeech(messages, null, {
      answerOnly: true,
      turnRunning: true
    })

    expect(selected).toBeNull()
  })

  it('preserves boundaries between answer text parts', () => {
    const messages = toChatMessages([
      { role: 'user', content: 'List the open tasks.', timestamp: 1 },
      {
        role: 'assistant',
        content: 'I will check the task list first.',
        timestamp: 2,
        tool_calls: [{ id: 'tc', function: { name: 'read_file', arguments: '{}' } }]
      },
      { role: 'tool', tool_call_id: 'tc', content: 'ok', timestamp: 3 },
      { role: 'assistant', content: 'You have seven', timestamp: 4 },
      { role: 'assistant', content: 'open tasks.', timestamp: 5 }
    ])

    const selected = collectUnspokenTurnSpeech(messages, null, { answerOnly: true })

    expect(selected?.text).toBe('You have seven open tasks.')
  })

  it('returns the growing answer so the existing cutter can hold its partial tail', () => {
    const messages = [
      {
        id: 'live-answer',
        role: 'assistant',
        parts: [{ type: 'text', text: 'First answer sentence. Second answer sentence. Third partial' }],
        pending: true
      }
    ] as unknown as ChatMessage[]

    const selected = collectUnspokenTurnSpeech(messages, null, {
      answerOnly: true,
      turnRunning: true
    })

    expect(selected?.text).toBe('First answer sentence. Second answer sentence. Third partial')
  })

  it('keeps the id and text prefix stable when the turn settles', () => {
    const note = {
      id: 'note',
      role: 'assistant',
      parts: [{ type: 'text', text: 'I will check the task list.' }],
      pending: false,
      interim: true
    } as unknown as ChatMessage

    const answer = {
      id: 'answer',
      role: 'assistant',
      parts: [
        { type: 'tool-call', toolCallId: 'tc', toolName: 'read_file', args: {}, argsText: '{}', result: 'ok' },
        { type: 'text', text: 'You have seven tasks. Two are urgent.' }
      ],
      pending: true
    } as unknown as ChatMessage

    const running = collectUnspokenTurnSpeech([note, answer], null, { answerOnly: true, turnRunning: true })

    const settled = collectUnspokenTurnSpeech([note, { ...answer, pending: false }], null, {
      answerOnly: true,
      turnRunning: false
    })

    expect(running?.id).toBe('note')
    expect(settled?.id).toBe(running?.id)
    expect(settled?.text.startsWith(running?.text ?? '')).toBe(true)
    expect(settled?.text).toBe('You have seven tasks. Two are urgent.')
  })
})
