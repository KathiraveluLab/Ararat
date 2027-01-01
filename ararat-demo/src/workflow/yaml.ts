import { parseDocument } from 'yaml'
import type { Document, ScalarTag, Tags } from 'yaml'

const EXPONENT = /^[-+]?(\d[\d_]*\.[\d_]*|\.\d[\d_]*)[eE][-+]\d+$/

// Small changes to the YAML 1.1 rules of the "yaml" package, so that it reads values like PyYAML
// and writes numbers and dates back exactly as they were typed (1.50 stays 1.50).
function likePyYaml(tags: Tags): Tags {
  return tags.map((item) => {
    const tag = item as ScalarTag
    if (tag.tag.endsWith(':bool')) {
      return { ...tag, test: tag.test?.test('yes') ? /^(yes|true|on)$/i : /^(no|false|off)$/i }
    }
    if (/:(int|float|timestamp)$/.test(tag.tag)) {
      return {
        ...tag,
        test: tag.format === 'EXP' ? EXPONENT : tag.test,
        stringify: (node, ...rest) => node.source ?? tag.stringify!(node, ...rest),
      } as ScalarTag
    }
    return tag
  })
}

export function parseYaml(text: string): Document {
  const doc = parseDocument(text, {
    version: '1.1',
    compat: 'yaml-1.1',
    intAsBigInt: true,
    customTags: likePyYaml,
  })
  if (doc.errors.length > 0) throw new Error(`This is not valid YAML: ${doc.errors[0].message}`)
  return doc
}

// The options copy the style of the opened file, so an edit does not reformat the other lines.
export function writeYaml(doc: Document, original: string): string {
  const text = doc.toString({
    lineWidth: 0,
    indentSeq: !/^- /m.test(original),
    flowCollectionPadding: /[{[] \S/.test(original),
  })
  return original.includes('\r\n') ? text.replace(/\r?\n/g, '\r\n') : text // Windows line endings
}
