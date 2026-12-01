/**
 * isTestCode: a leitura do fonte e por linguagem. Rust e a unica entrada;
 * qualquer outra linguagem fica so com as leituras de caminho e de nome.
 */
import { describe, it, expect } from 'vitest';
import { isTestCode } from '../src/graph/test-code';
import type { Node } from '../src/types';

const RUST_SOURCE = ['pub fn real() {}', '', '#[cfg(test)]', 'mod tests {', '    fn helper() {}', '}', ''].join('\n');

const node = (language: string, startLine: number, filePath = 'src/lib_util.x'): Node =>
  ({ id: `n-${language}-${startLine}`, kind: 'function', name: 'f', qualifiedName: 'f', filePath, language, startLine, endLine: startLine }) as unknown as Node;

describe('isTestCode: leitor de fonte por linguagem', () => {
  it('Rust dentro de #[cfg(test)] mod e teste (comportamento anterior)', () => {
    expect(isTestCode(node('rust', 5, 'src/a.rs'), () => RUST_SOURCE)).toBe(true);
    expect(isTestCode(node('rust', 1, 'src/a.rs'), () => RUST_SOURCE)).toBe(false);
  });

  it('Rust sem leitor de arquivos pula a leitura do fonte', () => {
    expect(isTestCode(node('rust', 5, 'src/a.rs'))).toBe(false);
  });

  it('linguagem sem leitor nao usa o fonte, mesmo que ele pareca Rust', () => {
    let leu = false;
    const reader = (): string => { leu = true; return RUST_SOURCE; };
    expect(isTestCode(node('python', 5, 'src/a.py'), reader)).toBe(false);
    expect(leu).toBe(false);
  });

  it('nome herdado de Object.prototype nao vira leitor', () => {
    expect(isTestCode(node('constructor', 5, 'src/a.x'), () => RUST_SOURCE)).toBe(false);
    expect(isTestCode(node('toString', 5, 'src/a.x'), () => RUST_SOURCE)).toBe(false);
  });
});
