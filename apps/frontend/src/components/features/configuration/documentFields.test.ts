import { describe, expect, it } from 'vitest';

import {
  documentFields,
  documentText,
  fieldValue,
  keepsItsValues,
  pathLabel,
  pathPointer,
  sameJson,
  withFieldTexts,
  type JsonObject,
} from './documentFields';

const CATALOG: JsonObject = {
  models: [
    {
      id: 'example-chat',
      context_length: 4096,
      supports_tools: false,
      supported_params: ['temperature', 'top_p'],
      pricing: { prompt: '0' },
      route: [{ base_url: '${EXAMPLE_UPSTREAM_BASE_URL}', weight: 1.5, region: null }],
    },
  ],
};

/** Each field as `label kind text`, in order. */
function summary(document: JsonObject) {
  return documentFields(document).map((field) => `${field.label} ${field.kind} ${field.text}`);
}

describe('documentFields', () => {
  it('shows an empty list or object, which could hold strings or objects alike, but types nothing', () => {
    const document = { local_deployment: [], branding: {}, name: 'x' };
    expect(summary(document)).toEqual([
      'local_deployment empty []',
      'branding empty {}',
      'name string x',
    ]);
    expect(fieldValue('empty', 'anything')).toEqual({ error: 'Add to it in JSON.' });
    expect(withFieldTexts(document, documentFields(document), {}).document).toEqual(document);
  });

  it('names each field by its path, and quotes a key that is no plain name', () => {
    expect(pathLabel(['models', 0, 'route', 1, 'base_url'])).toBe('models[0].route[1].base_url');
    expect(pathLabel(['labels', 'a.b', 'x y'])).toBe('labels["a.b"]["x y"]');
    expect(pathLabel(['provider-id'])).toBe('provider-id');
    expect(pathPointer(['models', 0, 'a/b', 'c~d'])).toBe('/models/0/a~1b/c~0d');
  });
});

describe('fieldValue', () => {
  it('says what a number or a switch takes, and accepts nothing else', () => {
    for (const text of ['', 'abc', '0x10', 'Infinity', '1.', '01', '1,5']) {
      expect(fieldValue('number', text)).toEqual({ error: 'Enter a number.' });
    }
    for (const text of ['', 'yes', '1', 'on']) {
      expect(fieldValue('boolean', text)).toEqual({ error: 'Enter true or false.' });
    }
  });

  it('refuses a number JavaScript cannot hold as written, which a save would change', () => {
    expect(fieldValue('number', '9007199254740991')).toEqual({ value: 9007199254740991 });
    expect(fieldValue('number', '9007199254740993')).toEqual({
      error: 'Too long an integer to keep exactly. Set it in JSON.',
    });
    expect(fieldValue('number', '1e400')).toEqual({ error: 'Too large a number. Set it in JSON.' });
    // A decimal or an exponent is a double for the gateway too.
    expect(fieldValue('number', '1e20')).toEqual({ value: 1e20 });
  });

  it('leaves a value never set unset when it is left empty or null', () => {
    for (const text of ['', '  ', 'null', ' null ', 'NULL']) {
      expect(fieldValue('null', text)).toEqual({ value: null });
    }
  });

  it('reads true or false typed into a value never set as a switch', () => {
    expect(fieldValue('null', 'true')).toEqual({ value: true });
    expect(fieldValue('null', ' False ')).toEqual({ value: false });
    expect(fieldValue('null', 'TRUE')).toEqual({ value: true });
  });

  it('reads a JSON number typed into a value never set as a number', () => {
    expect(fieldValue('null', '131072')).toEqual({ value: 131072 });
    expect(fieldValue('null', ' -2.5 ')).toEqual({ value: -2.5 });
    expect(fieldValue('null', '1e3')).toEqual({ value: 1000 });
    expect(fieldValue('null', '0')).toEqual({ value: 0 });
    expect(fieldValue('null', '9007199254740991')).toEqual({ value: 9007199254740991 });
  });

  it('reads anything that is no JSON number as text, which JavaScript would take', () => {
    for (const text of [
      '0x10',
      '1e',
      ' 1e',
      'Infinity',
      '-Infinity',
      'NaN',
      '1.',
      '.5',
      '01',
      '+1',
      '1,5',
      '1_000',
    ]) {
      expect(fieldValue('null', text)).toEqual({ value: text });
    }
    expect(fieldValue('null', 'eu-west')).toEqual({ value: 'eu-west' });
    expect(fieldValue('null', 'yes')).toEqual({ value: 'yes' });
  });

  it('refuses a number in a value never set that JavaScript would change, not taking it as text', () => {
    expect(fieldValue('null', '9007199254740993')).toEqual({
      error: 'Too long an integer to keep exactly. Set it in JSON.',
    });
    expect(fieldValue('null', '1e400')).toEqual({ error: 'Too large a number. Set it in JSON.' });
  });

  it('takes a quoted text typed into a value never set as the text it quotes', () => {
    expect(fieldValue('null', '"123"')).toEqual({ value: '123' });
    expect(fieldValue('null', ' "true" ')).toEqual({ value: 'true' });
    expect(fieldValue('null', '"null"')).toEqual({ value: 'null' });
    expect(fieldValue('null', '""')).toEqual({ value: '' });
    expect(fieldValue('null', '"a \\"b\\""')).toEqual({ value: 'a "b"' });
    // Not one JSON string: kept as typed.
    expect(fieldValue('null', '"')).toEqual({ value: '"' });
    expect(fieldValue('null', '"a" and "b"')).toEqual({ value: '"a" and "b"' });
  });

  it('shows what a value never set became as text that reads back as the same value', () => {
    for (const text of ['', 'null', 'true', 'false', '131072', '-2.5', '1e3', 'eu-west', '"123"']) {
      const typed = fieldValue('null', text);
      if (typed.error !== undefined) throw new Error(typed.error);
      // Saved and read again, the field takes the kind of its new value.
      const [field] = documentFields({ value: typed.value });
      expect(fieldValue(field.kind, field.text)).toEqual({ value: typed.value });
    }
  });
});

describe('keepsItsValues', () => {
  it('keeps what a round trip changes only in how it is written', () => {
    // A long decimal and an exponent are doubles for the gateway too.
    expect(keepsItsValues('{"weight": 1.0, "big": 1e300, "p": 0.1000000000000000055}')).toBe(true);
    // Digits in a string are text, escaped quotes included.
    expect(keepsItsValues('{"note": "id 9007199254740993 \\" 12345678901234567890"}')).toBe(true);
    expect(keepsItsValues('')).toBe(true);
  });
});

describe('withFieldTexts', () => {
  const fields = documentFields(CATALOG);
  const id = (label: string) => fields.find((field) => field.label === label)!.id;

  it('leaves a value that does not convert as it was, and says why', () => {
    const { document, errors } = withFieldTexts(CATALOG, fields, {
      [id('models[0].context_length')]: '8k',
    });

    expect(errors).toEqual({ [id('models[0].context_length')]: 'Enter a number.' });
    expect(sameJson(document, CATALOG)).toBe(true);
  });

  it('keeps a key named __proto__ a key of the document', () => {
    const document = JSON.parse('{"__proto__": {"x": "1"}}') as JsonObject;
    const own = documentFields(document);
    const { document: next } = withFieldTexts(document, own, { [own[0].id]: '2' });

    expect(own.map((field) => field.label)).toEqual(['__proto__.x']);
    expect(Object.prototype.hasOwnProperty.call(next, '__proto__')).toBe(true);
    expect(JSON.parse(documentText(next))).toEqual(JSON.parse('{"__proto__": {"x": "2"}}'));
    expect(({} as { x?: string }).x).toBeUndefined();
  });
});
