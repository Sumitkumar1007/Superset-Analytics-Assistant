/**
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */
import { useEffect, useRef, useState } from 'react';
import { css, useTheme } from '@apache-superset/core/theme';
import { t } from '@apache-superset/core/translation';
import { SupersetClient } from '@superset-ui/core';
import {
  Button,
  Icons,
  Input,
  SafeMarkdown,
  Tooltip,
} from '@superset-ui/core/components';

type ChatRole = 'assistant' | 'user';
type ContextCardType = 'chart' | 'dashboard' | 'dataset';

type ContextCard = {
  type: ContextCardType;
  id: number;
  title: string;
  subtitle?: string;
  url?: string;
  preview_url?: string;
  source?: string;
  metadata?: {
    charts?: string[];
    columns?: { name: string; type?: string }[];
    datasource?: string;
    metrics?: string[];
    schema?: string;
  };
};

type SqlValue = string | number | boolean | null;

type SqlArtifact = {
  type: 'sql';
  title: string;
  dataset_id?: number;
  dataset_name?: string;
  database_id?: number;
  schema?: string;
  sql: string;
  explanation?: string;
  status?: string;
  error?: string;
  row_count?: number;
  execution_time_ms?: number | null;
  columns?: { name: string; type?: string }[];
  rows?: Record<string, SqlValue>[];
};

type ChartDataArtifact = {
  type: 'chart_data';
  title: string;
  viz_type?: string;
  dataset_name?: string;
  preview_url?: string;
  row_count?: number;
  columns?: { name: string; type?: string }[];
  rows?: Record<string, SqlValue>[];
};

type ChatArtifact = SqlArtifact | ChartDataArtifact;

type ChatMessage = {
  role: ChatRole;
  content: string;
  cards?: ContextCard[];
  artifacts?: ChatArtifact[];
  contextSummary?: string;
  suggestions?: string[];
};

type ConversationTurn = Pick<ChatMessage, 'role' | 'content'>;

type ChatStreamEvent =
  | { type: 'delta'; text?: string }
  | {
      type: 'done';
      context_summary?: string;
      cards?: ContextCard[];
      artifacts?: ChatArtifact[];
      suggestions?: string[];
    }
  | { type: 'error'; message?: string };

const starterPrompts = [
  t('Summarize this page'),
  t('Show the biggest changes'),
  t('Find the top performers'),
];

const cardTypeLabel = {
  chart: t('Chart'),
  dashboard: t('Dashboard'),
  dataset: t('Dataset'),
};

const assistantBrand = {
  plum: '#74358f',
  plumDark: '#512062',
  plumSoft: '#f4edf7',
  green: '#75b843',
  greenSoft: '#edf8e7',
  ink: '#21182a',
};

function pageContext() {
  return {
    href: window.location.href,
    pathname: window.location.pathname,
    search: window.location.search,
    title: document.title,
  };
}

function requestErrorMessage(error: unknown) {
  if (error instanceof Error && error.message) {
    return error.message;
  }
  if (
    typeof error === 'object' &&
    error !== null &&
    'message' in error &&
    typeof error.message === 'string'
  ) {
    return error.message;
  }
  return '';
}

function isStandalonePreview() {
  return (
    window.self !== window.top ||
    new URLSearchParams(window.location.search).get('standalone') === '1'
  );
}

function recentConversation(messages: ChatMessage[]): ConversationTurn[] {
  return messages
    .filter(message => message.content.trim())
    .slice(-8)
    .map(message => ({
      role: message.role,
      content: message.content.trim().slice(0, 800),
    }));
}

export default function Chatbot() {
  const theme = useTheme();
  const hideChatbot = isStandalonePreview();
  const [open, setOpen] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      role: 'assistant',
      content: t(
        'Hello! I’m here to help you explore this dashboard, understand charts, and get insights from your data.',
      ),
    },
  ]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [showThinking, setShowThinking] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [openEvidence, setOpenEvidence] = useState<Record<string, boolean>>({});
  const pendingTextRef = useRef('');
  const typingTimerRef = useRef<number>();
  const typingIdleResolversRef = useRef<(() => void)[]>([]);

  const updateStreamingMessage = (
    updater: (message: ChatMessage) => ChatMessage,
  ) => {
    setMessages(items => {
      const nextItems = [...items];
      const lastIndex = nextItems.length - 1;
      const lastMessage = nextItems[lastIndex];
      if (lastMessage?.role === 'assistant') {
        nextItems[lastIndex] = updater(lastMessage);
      }
      return nextItems;
    });
  };

  const resolveTypingIdle = () => {
    if (pendingTextRef.current || typingTimerRef.current) {
      return;
    }
    typingIdleResolversRef.current.splice(0).forEach(resolve => resolve());
  };

  const scheduleTypewriter = () => {
    if (typingTimerRef.current) {
      return;
    }

    typingTimerRef.current = window.setTimeout(() => {
      const nextText = pendingTextRef.current.slice(0, 5);
      pendingTextRef.current = pendingTextRef.current.slice(nextText.length);
      typingTimerRef.current = undefined;

      if (nextText) {
        updateStreamingMessage(message => ({
          ...message,
          content: `${message.content}${nextText}`,
        }));
      }

      if (pendingTextRef.current) {
        scheduleTypewriter();
      } else {
        resolveTypingIdle();
      }
    }, 18);
  };

  const queueStreamingText = (text: string) => {
    setShowThinking(false);
    pendingTextRef.current = `${pendingTextRef.current}${text}`;
    scheduleTypewriter();
  };

  const waitForTypewriterIdle = () => {
    if (!pendingTextRef.current && !typingTimerRef.current) {
      return Promise.resolve();
    }
    return new Promise<void>(resolve => {
      typingIdleResolversRef.current.push(resolve);
    });
  };

  const clearTypewriterQueue = () => {
    pendingTextRef.current = '';
    if (typingTimerRef.current) {
      window.clearTimeout(typingTimerRef.current);
      typingTimerRef.current = undefined;
    }
    resolveTypingIdle();
  };

  useEffect(
    () => () => {
      clearTypewriterQueue();
    },
    [],
  );

  const handleStreamEvent = (event: ChatStreamEvent) => {
    if (event.type === 'delta' && event.text) {
      queueStreamingText(event.text);
      return;
    }

    if (event.type === 'done') {
      setShowThinking(false);
      updateStreamingMessage(message => ({
        ...message,
        contextSummary: event.context_summary,
        cards: event.cards || [],
        artifacts: event.artifacts || [],
        suggestions: event.suggestions || [],
      }));
      return;
    }

    if (event.type === 'error') {
      setShowThinking(false);
      throw new Error(event.message || t('Chatbot request failed.'));
    }
  };

  const readChatStream = async (response: Response) => {
    if (!response.ok) {
      throw new Error(`${response.status} ${response.statusText}`.trim());
    }
    if (!response.body) {
      throw new Error(t('Streaming is not supported by this browser.'));
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';
      lines.forEach(line => {
        const trimmed = line.trim();
        if (trimmed) {
          handleStreamEvent(JSON.parse(trimmed) as ChatStreamEvent);
        }
      });
    }

    const finalLine = buffer.trim();
    if (finalLine) {
      handleStreamEvent(JSON.parse(finalLine) as ChatStreamEvent);
    }

    await waitForTypewriterIdle();
  };

  const sendMessage = async (content = input) => {
    const message = content.trim();
    if (!message || loading) {
      return;
    }

    const conversation = recentConversation(messages);

    setInput('');
    clearTypewriterQueue();
    setLoading(true);
    setShowThinking(true);
    setMessages(items => [
      ...items,
      { role: 'user', content: message },
      { role: 'assistant', content: '' },
    ]);

    try {
      const csrfToken = await SupersetClient.getCSRFToken();
      const response = await fetch('/api/v1/chatbot/message/stream', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          Accept: 'application/x-ndjson',
          'Content-Type': 'application/json',
          'X-CSRFToken': csrfToken || '',
        },
        body: JSON.stringify({
          message,
          page_context: pageContext(),
          conversation,
        }),
      });
      await readChatStream(response);
    } catch (error) {
      clearTypewriterQueue();
      setShowThinking(false);
      const details = requestErrorMessage(error);
      updateStreamingMessage(() => ({
        role: 'assistant',
        content: details
          ? t('Chatbot request failed: %s', details)
          : t('Chatbot request failed. Check server configuration.'),
      }));
    } finally {
      setLoading(false);
    }
  };

  const renderCardDetails = (card: ContextCard) => {
    if (card.type === 'dashboard' && card.metadata?.charts?.length) {
      return card.metadata.charts.slice(0, 4).join(', ');
    }
    return null;
  };

  const visibleMessageCards = (message: ChatMessage) => {
    if (message.artifacts?.length) {
      return [];
    }
    const cards = message.cards || [];
    const chartCard = cards.find(
      card => card.type === 'chart' && card.preview_url,
    );
    return chartCard ? [chartCard] : cards.slice(0, 1);
  };

  const formatSqlValue = (value: SqlValue) => {
    if (value === null) {
      return 'NULL';
    }
    if (typeof value === 'boolean') {
      return value ? 'true' : 'false';
    }
    return String(value);
  };

  const renderDataTable = (
    columns: { name: string; type?: string }[],
    rows: Record<string, SqlValue>[],
  ) => {
    if (!rows.length) {
      return null;
    }

    return (
      <div
        css={css`
          margin: 0 ${theme.sizeUnit * 3}px ${theme.sizeUnit * 3}px;
          max-height: 260px;
          overflow: auto;
          border: 1px solid ${theme.colorBorderSecondary};
          border-radius: ${theme.borderRadius}px;
        `}
      >
        <table
          css={css`
            width: 100%;
            border-collapse: collapse;
            font-size: ${theme.fontSizeSM}px;

            th,
            td {
              padding: ${theme.sizeUnit * 2}px;
              border-bottom: 1px solid ${theme.colorBorderSecondary};
              text-align: left;
              vertical-align: top;
              overflow-wrap: anywhere;
            }

            th {
              position: sticky;
              top: 0;
              background: ${theme.colorBgElevated};
              z-index: 1;
              font-weight: ${theme.fontWeightStrong};
            }

            tr:last-child td {
              border-bottom: 0;
            }
          `}
        >
          <thead>
            <tr>
              {columns.map(column => (
                <th key={column.name}>{column.name}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {columns.map(column => (
                  <td key={column.name}>
                    {formatSqlValue(row[column.name] ?? null)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  };

  const renderArtifact = (artifact: ChatArtifact, artifactIndex: number) => {
    if (artifact.type === 'chart_data') {
      const evidenceKey = `${artifact.type}-${artifact.title}-${artifactIndex}`;
      const evidenceOpen = Boolean(openEvidence[evidenceKey]);

      return (
        <div
          key={evidenceKey}
          css={css`
            border: 1px solid rgba(116, 53, 143, 0.14);
            border-radius: ${theme.sizeUnit * 3}px;
            margin-top: ${theme.sizeUnit * 2}px;
            background: ${theme.colorBgContainer};
            box-shadow: 0 8px 20px rgba(33, 24, 42, 0.04);
            overflow: hidden;
          `}
        >
          <div
            css={css`
              display: flex;
              align-items: center;
              justify-content: space-between;
              gap: ${theme.sizeUnit * 2}px;
              padding: ${theme.sizeUnit * 3}px;
              background: ${assistantBrand.greenSoft};
            `}
          >
            <div
              css={css`
                min-width: 0;
              `}
            >
              <strong>{t('Reference')}</strong>
              <div
                css={css`
                  color: ${theme.colorTextSecondary};
                  font-size: ${theme.fontSizeSM}px;
                  overflow: hidden;
                  text-overflow: ellipsis;
                  white-space: nowrap;
                `}
              >
                {artifact.title}
              </div>
            </div>
            <Button
              buttonStyle="secondary"
              buttonSize="small"
              css={css`
                border-color: transparent;
                background: ${theme.colorBgContainer};
                color: ${assistantBrand.plum};
                font-weight: ${theme.fontWeightStrong};
              `}
              onClick={() =>
                setOpenEvidence(items => ({
                  ...items,
                  [evidenceKey]: !items[evidenceKey],
                }))
              }
            >
              {evidenceOpen ? t('Hide') : t('Show')}
            </Button>
          </div>
          {evidenceOpen && artifact.preview_url && (
            <iframe
              title={artifact.title}
              src={artifact.preview_url}
              css={css`
                display: block;
                width: 100%;
                height: ${expanded ? 420 : 300}px;
                border: 0;
                background: ${theme.colorBgContainer};
              `}
            />
          )}
        </div>
      );
    }

    if (artifact.type !== 'sql') {
      return null;
    }

    const evidenceKey = `${artifact.type}-${artifact.title}-${artifactIndex}`;
    const evidenceOpen = Boolean(openEvidence[evidenceKey]);
    const columns = artifact.columns?.length
      ? artifact.columns
      : Object.keys(artifact.rows?.[0] || {}).map(name => ({ name }));
    const rows = artifact.rows || [];

    return (
      <div
        key={evidenceKey}
        css={css`
          border: 1px solid rgba(116, 53, 143, 0.14);
          border-radius: ${theme.sizeUnit * 3}px;
          margin-top: ${theme.sizeUnit * 2}px;
          background: ${theme.colorBgContainer};
          box-shadow: 0 8px 20px rgba(33, 24, 42, 0.04);
          overflow: hidden;
        `}
      >
        <div
          css={css`
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: ${theme.sizeUnit * 2}px;
            padding: ${theme.sizeUnit * 3}px;
            background: ${assistantBrand.greenSoft};
          `}
        >
          <div
            css={css`
              min-width: 0;
            `}
          >
            <strong>{t('Reference')}</strong>
            <div
              css={css`
                color: ${theme.colorTextSecondary};
                font-size: ${theme.fontSizeSM}px;
                overflow: hidden;
                text-overflow: ellipsis;
                white-space: nowrap;
              `}
            >
              {artifact.title}
            </div>
          </div>
          <div
            css={css`
              display: inline-flex;
              align-items: center;
              gap: ${theme.sizeUnit * 2}px;
            `}
          >
            <span
              css={css`
                color: ${artifact.status === 'success'
                  ? theme.colorSuccess
                  : theme.colorTextSecondary};
                font-size: ${theme.fontSizeSM}px;
                white-space: nowrap;
              `}
            >
              {artifact.status === 'success'
                ? t('Data checked')
                : t('Needs review')}
            </span>
            <Button
              buttonStyle="secondary"
              buttonSize="small"
              css={css`
                border-color: transparent;
                background: ${theme.colorBgContainer};
                color: ${assistantBrand.plum};
                font-weight: ${theme.fontWeightStrong};
              `}
              onClick={() =>
                setOpenEvidence(items => ({
                  ...items,
                  [evidenceKey]: !items[evidenceKey],
                }))
              }
            >
              {evidenceOpen ? t('Hide') : t('Show')}
            </Button>
          </div>
        </div>
        {evidenceOpen && (
          <>
            {artifact.explanation && (
              <div
                css={css`
                  padding: ${theme.sizeUnit * 3}px ${theme.sizeUnit * 3}px 0;
                  color: ${theme.colorTextSecondary};
                `}
              >
                {artifact.explanation}
              </div>
            )}
            <pre
              css={css`
                margin: ${theme.sizeUnit * 3}px;
                padding: ${theme.sizeUnit * 3}px;
                max-height: 180px;
                overflow: auto;
                border-radius: ${theme.borderRadius}px;
                background: ${theme.colorBgLayout};
                color: ${theme.colorText};
                white-space: pre-wrap;
                overflow-wrap: anywhere;
                font-size: ${theme.fontSizeSM}px;
              `}
            >
              {artifact.sql}
            </pre>
            {artifact.error && (
              <div
                css={css`
                  margin: 0 ${theme.sizeUnit * 3}px ${theme.sizeUnit * 3}px;
                  color: ${theme.colorError};
                `}
              >
                {artifact.error}
              </div>
            )}
            {renderDataTable(columns, rows)}
          </>
        )}
      </div>
    );
  };

  if (hideChatbot) {
    return null;
  }

  if (!open) {
    return (
      <Tooltip title={t('Analytics assistant')}>
        <Button
          aria-label={t('Open analytics assistant')}
          buttonStyle="primary"
          onClick={() => setOpen(true)}
          css={css`
            position: fixed;
            right: ${theme.sizeUnit * 6}px;
            bottom: ${theme.sizeUnit * 6}px;
            z-index: 1000;
            width: ${theme.sizeUnit * 14}px;
            height: ${theme.sizeUnit * 14}px;
            border-radius: 50%;
            padding: 0;
            background: ${assistantBrand.plum};
            border-color: ${assistantBrand.plum};
            box-shadow: 0 14px 34px rgba(81, 32, 98, 0.34);

            &:hover,
            &:focus {
              background: ${assistantBrand.plumDark};
              border-color: ${assistantBrand.plumDark};
            }
          `}
        >
          <Icons.CommentOutlined iconColor="light" />
        </Button>
      </Tooltip>
    );
  }

  return (
    <section
      aria-label={t('Analytics assistant')}
      css={css`
        position: fixed;
        right: ${theme.sizeUnit * 4}px;
        top: ${theme.sizeUnit * 16}px;
        bottom: ${theme.sizeUnit * 4}px;
        z-index: 1000;
        width: ${expanded
          ? `min(960px, calc(100vw - ${theme.sizeUnit * 8}px))`
          : `min(520px, calc(100vw - ${theme.sizeUnit * 8}px))`};
        display: flex;
        flex-direction: column;
        background: #fbfafc;
        border: 1px solid rgba(116, 53, 143, 0.18);
        border-radius: ${theme.sizeUnit * 4}px;
        box-shadow: 0 24px 70px rgba(33, 24, 42, 0.22);
        overflow: hidden;
      `}
    >
      <header
        css={css`
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: ${theme.sizeUnit * 3}px;
          padding: ${theme.sizeUnit * 4}px;
          background: ${assistantBrand.plum};
          color: ${theme.colorTextLightSolid};
        `}
      >
        <div
          css={css`
            display: flex;
            align-items: center;
            gap: ${theme.sizeUnit * 3}px;
            min-width: 0;
          `}
        >
          <div
            css={css`
              display: inline-flex;
              align-items: center;
              justify-content: center;
              width: ${theme.sizeUnit * 9}px;
              height: ${theme.sizeUnit * 9}px;
              border-radius: 50%;
              background: rgba(255, 255, 255, 0.18);
              color: ${theme.colorTextLightSolid};
              border: 1px solid rgba(255, 255, 255, 0.24);
              flex: 0 0 auto;
            `}
          >
            <Icons.CommentOutlined />
          </div>
          <div
            css={css`
              min-width: 0;
            `}
          >
            <strong>{t('Analytics assistant')}</strong>
            <div
              css={css`
                color: rgba(255, 255, 255, 0.78);
                font-size: ${theme.fontSizeSM}px;
                margin-top: ${theme.sizeUnit / 2}px;
              `}
            >
              {t('Ready to answer from this dashboard')}
            </div>
          </div>
        </div>
        <div
          css={css`
            display: flex;
            align-items: center;
            gap: ${theme.sizeUnit}px;

            button {
              color: ${theme.colorTextLightSolid};
            }
          `}
        >
          <Tooltip title={expanded ? t('Collapse') : t('Expand')}>
            <Button
              aria-label={
                expanded ? t('Collapse assistant') : t('Expand assistant')
              }
              buttonStyle="link"
              onClick={() => setExpanded(value => !value)}
            >
              {expanded ? <Icons.CompressOutlined /> : <Icons.ExpandOutlined />}
            </Button>
          </Tooltip>
          <Tooltip title={t('Close')}>
            <Button
              aria-label={t('Close analytics assistant')}
              buttonStyle="link"
              onClick={() => setOpen(false)}
            >
              <Icons.CloseOutlined />
            </Button>
          </Tooltip>
        </div>
      </header>
      <div
        css={css`
          flex: 1;
          overflow: auto;
          padding: ${theme.sizeUnit * 4}px;
          background: linear-gradient(180deg, #fbfafc 0%, #ffffff 100%);
        `}
      >
        {messages.map((message, index) => (
          <div
            key={`${message.role}-${index}`}
            css={css`
              display: flex;
              justify-content: ${message.role === 'user'
                ? 'flex-end'
                : 'flex-start'};
              margin-bottom: ${theme.sizeUnit * 3}px;
            `}
          >
            <div
              css={css`
                width: ${message.role === 'user' ? '85%' : '100%'};
                max-width: 100%;
              `}
            >
              <div
                css={css`
                  overflow-wrap: anywhere;
                  padding: ${theme.sizeUnit * 3}px ${theme.sizeUnit * 4}px;
                  border-radius: ${theme.sizeUnit * 4}px;
                  background: ${message.role === 'user'
                    ? assistantBrand.plumSoft
                    : theme.colorBgContainer};
                  border: 1px solid
                    ${message.role === 'user'
                      ? 'rgba(116, 53, 143, 0.16)'
                      : theme.colorBorderSecondary};
                  color: ${assistantBrand.ink};
                  box-shadow: ${message.role === 'user'
                    ? 'none'
                    : '0 8px 22px rgba(33, 24, 42, 0.05)'};

                  p {
                    margin: 0 0 ${theme.sizeUnit * 2}px;
                  }

                  p:last-child {
                    margin-bottom: 0;
                  }

                  ul,
                  ol {
                    margin: ${theme.sizeUnit * 2}px 0 ${theme.sizeUnit * 2}px
                      ${theme.sizeUnit * 4}px;
                    padding: 0;
                  }

                  strong {
                    font-weight: ${theme.fontWeightStrong};
                  }

                  table {
                    display: block;
                    width: 100%;
                    max-width: 100%;
                    margin: ${theme.sizeUnit * 3}px 0;
                    border-collapse: separate;
                    border-spacing: 0;
                    border: 1px solid rgba(116, 53, 143, 0.16);
                    border-radius: ${theme.sizeUnit * 2}px;
                    overflow-x: auto;
                    font-size: ${theme.fontSizeSM}px;
                    background: ${theme.colorBgContainer};
                  }

                  thead,
                  tbody,
                  tr {
                    width: 100%;
                  }

                  th,
                  td {
                    padding: ${theme.sizeUnit * 2}px ${theme.sizeUnit * 3}px;
                    border-bottom: 1px solid rgba(116, 53, 143, 0.1);
                    text-align: left;
                    vertical-align: top;
                    white-space: nowrap;
                  }

                  th:not(:last-child),
                  td:not(:last-child) {
                    border-right: 1px solid rgba(116, 53, 143, 0.1);
                  }

                  th {
                    background: ${assistantBrand.plumSoft};
                    color: ${assistantBrand.plumDark};
                    font-weight: ${theme.fontWeightStrong};
                  }

                  td:not(:first-of-type) {
                    text-align: right;
                    font-variant-numeric: tabular-nums;
                  }

                  tr:last-child td {
                    border-bottom: 0;
                  }

                  tr:nth-of-type(even) td {
                    background: rgba(244, 237, 247, 0.45);
                  }
                `}
              >
                <SafeMarkdown source={message.content} />
              </div>
              {message.artifacts?.map((artifact, artifactIndex) =>
                renderArtifact(artifact, artifactIndex),
              )}
              {visibleMessageCards(message).map(card => (
                <div
                  key={`${card.type}-${card.id}`}
                  css={css`
                    border: 1px solid rgba(116, 53, 143, 0.14);
                    border-radius: ${theme.sizeUnit * 3}px;
                    margin-top: ${theme.sizeUnit * 2}px;
                    padding: ${theme.sizeUnit * 3}px;
                    background: ${theme.colorBgContainer};
                    box-shadow: 0 8px 20px rgba(33, 24, 42, 0.04);
                  `}
                >
                  <div
                    css={css`
                      display: flex;
                      align-items: center;
                      justify-content: space-between;
                      gap: ${theme.sizeUnit * 2}px;
                    `}
                  >
                    <strong>{card.title}</strong>
                    <span
                      css={css`
                        color: ${theme.colorTextSecondary};
                        font-size: ${theme.fontSizeSM}px;
                      `}
                    >
                      {cardTypeLabel[card.type]}
                    </span>
                  </div>
                  {card.type === 'dashboard' && card.subtitle && (
                    <div
                      css={css`
                        color: ${theme.colorTextSecondary};
                        margin-top: ${theme.sizeUnit}px;
                      `}
                    >
                      {card.subtitle}
                    </div>
                  )}
                  {renderCardDetails(card) && (
                    <div
                      css={css`
                        color: ${theme.colorTextSecondary};
                        font-size: ${theme.fontSizeSM}px;
                        margin-top: ${theme.sizeUnit}px;
                        overflow-wrap: anywhere;
                      `}
                    >
                      {renderCardDetails(card)}
                    </div>
                  )}
                  {card.type === 'chart' && card.preview_url && (
                    <div
                      css={css`
                        margin-top: ${theme.sizeUnit * 3}px;
                        border: 1px solid ${theme.colorBorderSecondary};
                        border-radius: ${theme.borderRadius}px;
                        background: ${theme.colorBgLayout};
                        overflow: hidden;
                      `}
                    >
                      <iframe
                        title={card.title}
                        src={card.preview_url}
                        css={css`
                          display: block;
                          width: 100%;
                          height: 260px;
                          border: 0;
                          background: ${theme.colorBgContainer};
                        `}
                      />
                    </div>
                  )}
                  <div
                    css={css`
                      display: flex;
                      align-items: center;
                      justify-content: space-between;
                      margin-top: ${theme.sizeUnit * 2}px;
                    `}
                  >
                    <span
                      css={css`
                        color: ${theme.colorTextSecondary};
                        font-size: ${theme.fontSizeSM}px;
                      `}
                    >
                      {card.source}
                    </span>
                    {card.url && (
                      <Button
                        buttonStyle="link"
                        buttonSize="small"
                        onClick={() => window.location.assign(card.url || '/')}
                      >
                        {card.type === 'chart'
                          ? t('Open in Explore')
                          : t('Open')}
                      </Button>
                    )}
                  </div>
                </div>
              ))}
              {!!message.suggestions?.length && (
                <div
                  css={css`
                    margin-top: ${theme.sizeUnit * 3}px;
                    border-top: 1px solid rgba(116, 53, 143, 0.12);
                  `}
                >
                  <div
                    css={css`
                      padding: ${theme.sizeUnit * 3}px 0 ${theme.sizeUnit}px;
                      color: ${assistantBrand.ink};
                      font-weight: ${theme.fontWeightStrong};
                    `}
                  >
                    {t('Follow up')}
                  </div>
                  {message.suggestions.map(suggestion => (
                    <button
                      key={suggestion}
                      type="button"
                      disabled={loading}
                      css={css`
                        display: block;
                        width: 100%;
                        padding: ${theme.sizeUnit * 2}px 0;
                        border: 0;
                        border-top: 1px solid rgba(116, 53, 143, 0.08);
                        background: transparent;
                        color: ${theme.colorTextSecondary};
                        text-align: left;
                        cursor: ${loading ? 'not-allowed' : 'pointer'};
                        line-height: 1.4;

                        &:hover,
                        &:focus {
                          color: ${assistantBrand.plum};
                        }
                      `}
                      onClick={() => sendMessage(suggestion)}
                    >
                      {suggestion}
                    </button>
                  ))}
                </div>
              )}
            </div>
          </div>
        ))}
        {showThinking && (
          <div
            css={css`
              display: flex;
              justify-content: flex-start;
              margin-bottom: ${theme.sizeUnit * 3}px;
            `}
          >
            <div
              css={css`
                display: inline-flex;
                align-items: center;
                gap: ${theme.sizeUnit * 2}px;
                padding: ${theme.sizeUnit * 3}px ${theme.sizeUnit * 4}px;
                border-radius: ${theme.sizeUnit * 5}px;
                background: ${assistantBrand.greenSoft};
                color: ${assistantBrand.plum};
                font-weight: ${theme.fontWeightStrong};
              `}
            >
              <Icons.LoadingOutlined />
              <span>{t('Thinking...')}</span>
            </div>
          </div>
        )}
        {messages.length === 1 && (
          <div
            css={css`
              display: flex;
              flex-wrap: wrap;
              gap: ${theme.sizeUnit * 2}px;
            `}
          >
            {starterPrompts.map(prompt => (
              <Button
                key={prompt}
                buttonStyle="secondary"
                buttonSize="small"
                onClick={() => sendMessage(prompt)}
                css={css`
                  border-color: transparent;
                  border-radius: ${theme.sizeUnit * 5}px;
                  background: ${assistantBrand.greenSoft};
                  color: ${assistantBrand.plum};
                  font-weight: ${theme.fontWeightStrong};
                `}
              >
                {prompt}
              </Button>
            ))}
          </div>
        )}
      </div>
      <form
        onSubmit={event => {
          event.preventDefault();
          sendMessage();
        }}
        css={css`
          display: flex;
          gap: ${theme.sizeUnit * 2}px;
          padding: ${theme.sizeUnit * 4}px;
          background: ${theme.colorBgContainer};
          border-top: 1px solid rgba(116, 53, 143, 0.12);
        `}
      >
        <Input
          aria-label={t('Message')}
          value={input}
          disabled={loading}
          onChange={event => setInput(event.target.value)}
          placeholder={t('Ask about this page or workspace')}
          css={css`
            border-radius: ${theme.sizeUnit * 6}px;
          `}
        />
        <Button
          htmlType="submit"
          buttonStyle="primary"
          disabled={!input.trim() || loading}
          css={css`
            border-radius: ${theme.sizeUnit * 6}px;
            background: ${assistantBrand.plum};
            border-color: ${assistantBrand.plum};
            min-width: ${theme.sizeUnit * 18}px;

            &:hover,
            &:focus {
              background: ${assistantBrand.plumDark};
              border-color: ${assistantBrand.plumDark};
            }
          `}
        >
          {loading ? t('Sending') : t('Send')}
        </Button>
      </form>
    </section>
  );
}
