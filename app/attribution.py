"""Prospect-facing content never carries automatic AI attribution.

Generation provenance (provider, model, prompts, usage) stays in internal records. Emails, mockup
pictures, captions and alt text must not say "AI-generated", name a model or provider, or carry an
AI badge. A plain person's name such as Claude, or a business such as Gemini Plumbing, is not flagged;
model and attribution phrases are. A proposed product feature that uses AI ("AI-assisted repair
triage", "powered by AI" as a capability of the proposed product) is not attribution and is allowed.
"""
import re
import xml.etree.ElementTree as ET

# Who or what produced something: generic AI terms and named models, providers and tools.
TOOLS = (r'AI|A\.I\.|artificial intelligence|machine learning|an? (?:language |AI |image )?model|LLMs?|ChatGPT'
         r'|GPT[- ]?\d\w*|Claude|Gemini|Imagen|Nano Banana|Copilot|Midjourney|DALL[\s\-·.]?E|Stable Diffusion'
         r'|OpenAI|Anthropic|Google AI|Google DeepMind|DeepMind')
# Only named models, providers and tools: "powered by AI" can describe a proposed feature, "powered by Gemini" cannot.
NAMED = (r'Claude|Gemini|Imagen|Nano Banana|ChatGPT|GPT[- ]?\d\w*|Copilot|Midjourney|DALL[\s\-·.]?E|Stable Diffusion'
         r'|OpenAI|Anthropic|Google AI|Google DeepMind|DeepMind|an? (?:language |AI |image )?model|LLMs?')
PATTERNS = (
    # The artefact itself attributed to AI ("AI-generated"); "AI-assisted triage" describes a product feature.
    re.compile(r'\bA\.?I\.?[\s\-]*(?:generated|created|designed|made|written|drawn|rendered|illustrated)\b', re.I),
    re.compile(r'\b(?:generated|created|designed|made|produced|drawn|written|built|rendered|illustrated|enhanced)\s+'
               r'(?:entirely\s+|partly\s+|automatically\s+)?(?:by|with|using|via|through)\s+(?:the\s+)?(?:help\s+of\s+)?'
               rf'(?:{TOOLS})\b', re.I),
    re.compile(rf'\bpowered\s+by\s+(?:{NAMED})\b', re.I),
    re.compile(r'\b(?:Anthropic|OpenAI|ChatGPT|Midjourney|Stable Diffusion|DALL[\s\-·.]?E|Imagen|Nano[\s\-]?Banana'
               r'|Google\s+(?:AI|DeepMind|Gemini)|DeepMind|SynthID)\b', re.I),
    re.compile(r'\bclaude[\s\-](?:opus|sonnet|haiku|fable|mythos|instant|\d)', re.I),
    re.compile(r'\bgpt[\s\-]?\d', re.I),
    re.compile(r'\bgemini[\s\-](?:pro|ultra|flash|nano|argon|omni|\d)', re.I),
    re.compile(r'(?:✨\s*AI\b|\bAI\s*✨|\[AI\]|\(AI\))'),
)


def problems(text):
    """The attribution phrases found in one piece of prospect-facing text (empty when clean)."""
    if not isinstance(text, str):
        return []
    return sorted({match.group(0) for pattern in PATTERNS for match in pattern.finditer(text)})


def svg_texts(svg):
    data = svg.encode() if isinstance(svg, str) else svg
    tree = ET.fromstring(data)
    return [node.text or '' for node in tree.iter() if node.tag.rsplit('}', 1)[-1] in {'text', 'title'}]


def check(fields):
    """fields: {label: text}. Raises with the labels and phrases when any automatic attribution is present."""
    found = {label: hits for label, value in fields.items() if (hits := problems(value))}
    if found:
        raise ValueError('ai_attribution_in_prospect_content: prospect-facing content must not attribute the work '
                         'to AI or name a model or provider (' + '; '.join(f'{label}: {", ".join(hits)}'
                                                                           for label, hits in found.items()) + ').')
