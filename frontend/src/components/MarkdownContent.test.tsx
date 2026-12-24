import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { MarkdownContent } from './MarkdownContent';

describe('MarkdownContent', () => {
  it('renders headings, bold text, nested bullets, and code blocks cleanly without raw markers', () => {
    const md = [
      '### Comparative Analysis: Remote Work vs. Office Work',
      '',
      '#### **Productivity**',
      '* **Pros:**',
      '  * **Autonomy:** Flexible schedule.',
      '',
      '```python',
      'print("hello")',
      '```',
    ].join('\n');

    const html = renderToStaticMarkup(<MarkdownContent text={md} />);

    expect(html).toContain('Comparative Analysis: Remote Work vs. Office Work');
    expect(html).toContain('Productivity');
    expect(html).toContain('<strong');
    expect(html).toContain('Autonomy:');
    expect(html).toContain('print(&quot;hello&quot;)');
    expect(html).not.toContain('###');
    expect(html).not.toContain('**Productivity**');
  });
});
