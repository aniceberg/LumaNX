"""Keep Localizable.json in step with the strings the app and worker actually show."""
import ast
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CATALOG = ROOT/'Sources/LumaNX/Resources/Localizable.json'
HAN = re.compile('[一-鿿]')
# Worker templates use {n}; Swift format strings use printf placeholders.
PLACEHOLDER = re.compile(r'\{\d+\}|%(?:\d+\$)?(?:\.\d+)?[@dfs]')
# Bundled document file names are not shown as text.
UNTRANSLATED = re.compile(r'\.md$')

def catalog():
    return json.loads(CATALOG.read_text(encoding='utf-8'))

def source_texts():
    # Swift tests pin messages recorded in older job histories; those entries stay.
    paths = [*(ROOT/'Sources').rglob('*.swift'), *(ROOT/'Worker').rglob('*.py'), *(ROOT/'Worker').glob('*.cs'),
             *(ROOT/'tests/swift').glob('*.swift')]
    return [path.read_text(encoding='utf-8') for path in paths]

def appears(fragment, texts):
    # Sources spell newlines and quotes as escapes; the catalog stores them decoded.
    escaped = fragment.replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')
    return any(fragment in text or escaped in text for text in texts)

ESCAPES = {'n': '\n', 't': '\t', '"': '"', '\\': '\\', "'": "'", '0': '\0'}

def scan_literal(line, start, found):
    """Read the one-line literal opening at line[start]; return its catalog form ({n} per interpolation) and end.
    Literals nested inside interpolations are collected into `found` as well."""
    template, index, slot = '', start + 1, 0
    while index < len(line):
        char = line[index]
        if char == '"':
            return template, index + 1
        if char == '\\' and line[index + 1:index + 2] == '(':
            depth, index = 1, index + 2
            while index < len(line) and depth:
                if line[index] == '"':
                    nested, index = scan_literal(line, index, found)
                    found.append(nested)
                    continue
                depth += {'(': 1, ')': -1}.get(line[index], 0)
                index += 1
            template += '{%d}' % slot
            slot += 1
            continue
        if char == '\\':
            template += ESCAPES.get(line[index + 1:index + 2], line[index + 1:index + 2])
            index += 2
            continue
        template += char
        index += 1
    return template, index

def swift_literals():
    for path in sorted((ROOT/'Sources').rglob('*.swift')):
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if line.lstrip().startswith('//') or '"""' in line:
                continue
            index, found = 0, []
            while index < len(line):
                if line.startswith('//', index):
                    break
                if line[index] == '"':
                    template, index = scan_literal(line, index, found)
                    found.append(template)
                else:
                    index += 1
            for template in found:
                yield f'{path.relative_to(ROOT)}:{number}', template

class LocalizationCoverageTests(unittest.TestCase):
    def test_all_worker_messages_have_translations(self):
        translated = {entry['source'] for entry in catalog()}
        missing = []
        class Messages(ast.NodeVisitor):
            def check(self, value):
                if re.search('[一-鿿]',value) and value not in translated and value+'{0}' not in translated:
                    missing.append(value)
            def visit_Constant(self,node):
                if isinstance(node.value,str): self.check(node.value)
            def visit_JoinedStr(self,node):
                template=''; index=0
                for item in node.values:
                    if isinstance(item,ast.Constant): template+=item.value
                    else:
                        template+='{'+str(index)+'}';index+=1
                        self.visit(item.value)
                self.check(template)
        for path in (ROOT/'Worker').glob('*.py'):
            Messages().visit(ast.parse(path.read_text()))
        self.assertEqual(missing,[])

    def test_app_strings_have_translations(self):
        """Every Chinese literal in the app reaches L(), directly or through a helper such as GlassPanel."""
        translated = {entry['source'] for entry in catalog()}
        missing = [f'{where}: {template}' for where, template in swift_literals()
                   if HAN.search(template) and not UNTRANSLATED.search(template) and template not in translated]
        self.assertEqual(missing, [], 'add these to Localizable.json')

    def test_catalog_has_no_unused_entries(self):
        """An entry is used if its source, or each fragment between placeholders, appears in the app or worker."""
        texts = source_texts()
        unused = []
        for entry in catalog():
            fragments = [part for part in PLACEHOLDER.split(entry['source']) if part.strip()]
            if not fragments or not all(appears(part, texts) for part in fragments):
                unused.append(entry['source'])
        self.assertEqual(unused, [], 'remove these from Localizable.json or use them')

    def test_catalog_entries_are_unique_and_translated(self):
        entries = catalog()
        sources = [entry['source'] for entry in entries]
        self.assertEqual(sorted(s for s in set(sources) if sources.count(s) > 1), [])
        for entry in entries:
            self.assertTrue(entry['en'].strip(), entry['source'])
            self.assertIsNone(HAN.search(entry['en']), entry['source'])
            self.assertEqual(sorted(PLACEHOLDER.findall(entry['source'])), sorted(PLACEHOLDER.findall(entry['en'])), entry['source'])

if __name__=='__main__': unittest.main()
