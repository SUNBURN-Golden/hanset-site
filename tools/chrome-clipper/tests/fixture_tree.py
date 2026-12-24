"""Structural adapter for complete, explicitly nested fixture documents only."""
import html
from html.parser import HTMLParser
import json
import sys


class Tree(HTMLParser):
    CDATA_CONTENT_ELEMENTS = ('script', 'style', 'noscript', 'iframe', 'textarea', 'title')
    VOID = set('area base br col embed hr img input link meta param source track wbr'.split())

    def __init__(self, source):
        super().__init__()
        self.stack = [{'tag': '#document', 'children': []}]
        self.feed(source)
        self.close()
        if len(self.stack) != 1:
            raise ValueError('unclosed fixture element')
        self.root, = self.stack[0]['children']
        if self.root['tag'] != 'html' or [e['tag'] for e in self.root['children']] != ['head', 'body']:
            raise ValueError('explicit html/head/body required')

    def append(self, node):
        parent = self.stack[-1]
        parent['content' if parent['tag'] == 'template' else 'children'].append(node)

    def handle_starttag(self, tag, attrs):
        node = dict(tag=tag, attrs={k: v or '' for k, v in attrs}, children=[])
        if len(attrs) != len(node['attrs']):
            raise ValueError('duplicate attribute')
        if tag == 'template':
            node['content'] = []
        self.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if self.stack.pop()['tag'] != tag:
            raise ValueError('unexpected closing tag ' + tag)

    def handle_startendtag(self, tag, attrs):
        if tag not in self.VOID:
            raise ValueError('self-closing non-void tag')
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self.stack[-1]['tag'] in ('title', 'textarea'):
            data = html.unescape(data)
        self.append(data)

    def handle_decl(self, decl):
        if decl.lower() != 'doctype html':
            raise ValueError(decl)


json.dump([Tree(source).root for source in json.load(sys.stdin)], sys.stdout)
