# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded declarative UI authored by the current host model, never executable code."""
from __future__ import annotations
import json
from typing import Annotated, Literal, Union
from pydantic import BaseModel, ConfigDict, Field, model_validator

Key = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Label = Annotated[str, Field(min_length=1, max_length=120)]
Text = Annotated[str, Field(min_length=1, max_length=2000)]
ActionReference = Annotated[Key, Field(description=(
    "ID of exactly one entry in document.actions. Every option, question and slider needs "
    "its own distinct action_id across the whole document; never share an action between inputs."
))]

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

class ContextReference(Strict):
    """An exact current evidence record, not a project/brand or an invented reference."""
    kind: Literal["artifact", "feedback", "project_source", "designer_memory", "memory"]
    id: Key
    revision: Annotated[int, Field(ge=1, description=(
        "Use the cited record's project_revision for artifact/feedback, or its own revision "
        "for project_source/memory/designer_memory. Not the current project revision."
    ))]
    sha256: Annotated[Hash, Field(description=(
        "Exact artifact sha256, source text_sha256, or SHA-256 of the complete stored "
        "feedback text/memory statement as UTF-8. Never hash an excerpt or guess a digest."
    ))]

class Action(Strict):
    id: Annotated[Key, Field(description="Unique action ID; referenced by exactly one option, question or slider.")]
    label: Label
    instruction: Annotated[Text, Field(description="Model-authored implementation proposal, not user text or approval. Returned separately as app_proposed_context after a reported selection; it must not expand or contradict the visible labels and literal input.")]
    kind: Literal["revision", "clarification"] = "revision"

class Explanation(Strict):
    kind: Literal["explanation"]
    id: Key
    text: Text

Color = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
SceneX = Annotated[float, Field(ge=0, le=320, allow_inf_nan=False)]
SceneY = Annotated[float, Field(ge=0, le=200, allow_inf_nan=False)]


class SceneBox(Strict):
    x: SceneX
    y: SceneY
    width: Annotated[float, Field(gt=0, le=320, allow_inf_nan=False)]
    height: Annotated[float, Field(gt=0, le=200, allow_inf_nan=False)]

    @model_validator(mode="after")
    def fits_viewbox(self):
        if self.x + self.width > 320 or self.y + self.height > 200:
            raise ValueError("Scene boxes must fit the fixed 320 by 200 viewbox")
        return self


class SceneRect(SceneBox):
    kind: Literal["rect"]
    fill: Color
    radius: Annotated[float, Field(ge=0, le=32, allow_inf_nan=False)] = 0


class SceneEllipse(SceneBox):
    kind: Literal["ellipse"]
    fill: Color


class SceneLine(Strict):
    kind: Literal["line"]
    x1: SceneX
    y1: SceneY
    x2: SceneX
    y2: SceneY
    color: Color
    stroke_width: Annotated[float, Field(ge=1, le=12, allow_inf_nan=False)] = 1


class SceneText(SceneBox):
    kind: Literal["text"]
    text: Annotated[str, Field(min_length=1, max_length=120, pattern=r"\S", description="Actual selected design/brief wording where available; plain text, never markup. Fit it legibly inside the box.")]
    font: Literal["sans", "serif", "mono"] = "sans"
    font_size: Annotated[float, Field(ge=8, le=64, allow_inf_nan=False)] = 24
    weight: Literal[400, 500, 600, 700, 800, 900] = 600
    tracking: Literal["tight", "normal", "wide"] = "normal"
    casing: Literal["preserve", "upper"] = "preserve"
    content_language: Annotated[str, Field(min_length=2, max_length=35, pattern=r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*$", description="Language of this authored text only; never inferred from interface locale. Null preserves locale-neutral casing.")] | None = None
    direction: Literal["auto", "ltr", "rtl"] = "auto"
    align: Literal["left", "center", "right"] = "left"
    color: Color = "#20201F"


class SceneCrop(Strict):
    x: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] = 0
    y: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] = 0
    width: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)] = 1
    height: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)] = 1

    @model_validator(mode="after")
    def fits_source(self):
        if self.x + self.width > 1 or self.y + self.height > 1:
            raise ValueError("Normalized crop must fit the source image")
        return self


class SceneArtifact(SceneBox):
    kind: Literal["artifact"]
    artifact_id: Annotated[Key, Field(description="Exact existing project artifact ID with a verified unexpired preview. Inspect the real image; no URL, invented image or generated-result claim.")]
    crop: SceneCrop = Field(default_factory=SceneCrop, description="Normalized crop of the actual inspected image. If a tighter crop cannot be inspected, keep the full-image default rather than guessing the subject's location.")


SceneElement = Annotated[Union[SceneRect, SceneEllipse, SceneLine, SceneText, SceneArtifact], Field(discriminator="kind")]


class DirectionThumbnail(Strict):
    """A direction example on a fixed 320 by 200 viewbox, never a completed revision. Flat renderer-owned primitives only; generic fonts are approximations, not named brand fonts."""
    kind: Literal["scene"]
    alt: Annotated[str, Field(min_length=1, max_length=240, pattern=r"\S", description="Meaningful plain-text description of this visual direction.")]
    background: Annotated[Color, Field(description="Required explicit scene background. Text on a known solid underlay needs at least 3:1 contrast; text over imagery or overlapping content still needs visual inspection.")]
    elements: Annotated[list[SceneElement], Field(min_length=1, max_length=12)]


class Option(Strict):
    # Published authoring contract; the compose boundary enforces this for new
    # writes while stored pre-thumbnail interactions remain readable.
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["thumbnail"], "properties": {"thumbnail": {"type": "object"}, "artifact_id": {"type": "null"}}},
        {"required": ["artifact_id"], "properties": {"artifact_id": {"type": "string"}, "thumbnail": {"type": "null"}}},
    ]})
    id: Key
    label: Label
    detail: Annotated[str, Field(max_length=400)] = ""
    action_id: ActionReference
    artifact_id: Annotated[Key | None, Field(description="New options need exactly one visual: artifact_id OR thumbnail. Use artifact_id only for a real variant in this project with a verified unexpired preview; no invented variant IDs.")] = None
    thumbnail: Annotated[DirectionThumbnail | None, Field(description="New options need thumbnail OR artifact_id, never both. Author a meaningful visual direction from this brief: typography, palette, mini layout or a combination. No repeated base-image stand-ins, arbitrary CSS/HTML/URLs/fonts, or claims of completed artwork. Legacy stored text-only options remain readable.")] = None

class Options(Strict):
    """Two to six meaningful alternatives, each mapped to a different action. Count and content follow the actual decision."""
    kind: Literal["options"]
    id: Key
    title: Label
    options: Annotated[list[Option], Field(min_length=2, max_length=6)]

class VisualChoice(Strict):
    """Read-only navigation to one real design, never an apply/approval action."""
    id: Key
    label: Label
    detail: Annotated[str, Field(max_length=400)] = ""
    artifact_id: Annotated[Key, Field(description="Separate real project artifact with verified unexpired preview; no board, scene, URL or invented ID.")]

class VisualChoices(Strict):
    """Image-backed direction cards. A click opens the exact artifact and revision field; it creates no request, feedback, approval or final selection."""
    kind: Literal["visual_choices"]
    id: Key
    title: Label
    choices: Annotated[list[VisualChoice], Field(min_length=2, max_length=6)]

class Comparison(Strict):
    """Informational comparison of two distinct real project artifacts with unexpired previews; no action_id."""
    kind: Literal["comparison"]
    id: Key
    title: Label
    artifact_ids: Annotated[list[Key], Field(min_length=2, max_length=2)]

class Slider(Strict):
    kind: Literal["slider"]
    id: Key
    title: Label
    action_id: ActionReference
    minimum: Annotated[float, Field(ge=-10000, le=10000, allow_inf_nan=False)]
    maximum: Annotated[float, Field(ge=-10000, le=10000, allow_inf_nan=False)]
    step: Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)]
    initial: Annotated[float, Field(ge=-10000, le=10000, allow_inf_nan=False)]
    unit: Annotated[str, Field(max_length=20)] = ""

class Question(Strict):
    kind: Literal["question"]
    id: Key
    title: Label
    action_id: ActionReference
    placeholder: Annotated[str, Field(max_length=160)] = ""

class Group(Strict):
    kind: Literal["group"]
    id: Key
    title: Label
    children: Annotated[list["Node"], Field(min_length=1, max_length=8)]

Node = Annotated[Union[Explanation, Options, VisualChoices, Comparison, Slider, Question, Group], Field(discriminator="kind")]
Group.model_rebuild()

class InteractionDocument(Strict):
    """Bounded declarative decision. All input action_ids are distinct and match the complete actions list one-to-one. Explanation/comparison/group/visual_choices nodes have no actions. No executable fields."""
    project_id: Key
    base_artifact_id: Annotated[Key, Field(description="Actual selected artifact ID from fresh workspace state, including an explicitly selected older version.")]
    base_sha256: Annotated[Hash, Field(description="Exact registered sha256 of base_artifact_id; read get_artifact or workspace artifacts.")]
    observed_project_revision: Annotated[int, Field(ge=1, description="Fresh get_design_workspace.project.revision or get_project.revision; distinct from the artifact's historical project_revision.")]
    input_request_id: Annotated[Key | None, Field(description="Only a real stored request this decision follows; otherwise omit. Invalidated ancestry cannot be repaired by removing this link.")] = None
    title: Label
    rationale: Annotated[str, Field(min_length=1, max_length=1000)]
    context_refs: Annotated[list[ContextReference], Field(max_length=20, description="Only evidence actually used, from fresh scoped reads. Empty only if no separate stored context was used; never drop a dependency to bypass invalidation.")]
    nodes: Annotated[list[Node], Field(min_length=1, max_length=8, description="Select useful node kinds for this request; no fixed card count. At most 32 nodes total, four nesting levels and one slider; entire document at most 24000 UTF-8 bytes.")]
    actions: Annotated[list[Action], Field(max_length=12, description="Exactly one distinct action for each option and each question/slider. No unreferenced actions; do not add a submit action for the options group.")]


# Synthetic shape example only; the host adapts wording/colors to its actual brief.
COMPOSITION_EXAMPLE = {'nodes': [{'kind': 'options',
            'id': 'type_choice',
            'title': 'Choose a type direction',
            'options': [{'id': 'quiet',
                         'label': 'Quiet hierarchy',
                         'detail': 'Serif type and open spacing give the heading a calmer rhythm.',
                         'action_id': 'apply_quiet',
                         'thumbnail': {'kind': 'scene',
                                       'alt': 'The project heading in a calm serif composition on pale '
                                              'purple.',
                                       'background': '#F1EBF7',
                                       'elements': [{'kind': 'rect',
                                                     'x': 24,
                                                     'y': 28,
                                                     'width': 40,
                                                     'height': 5,
                                                     'fill': '#8556B0'},
                                                    {'kind': 'text',
                                                     'x': 24,
                                                     'y': 57,
                                                     'width': 272,
                                                     'height': 116,
                                                     'text': 'SESSİZ YÖRÜNGE',
                                                     'font': 'serif',
                                                     'font_size': 34,
                                                     'weight': 500,
                                                     'color': '#2C153D'}]}},
                        {'id': 'bold',
                         'label': 'Bold hierarchy',
                         'detail': 'Bold sans type and reversed contrast make the heading the strongest '
                                   'focal point.',
                         'action_id': 'apply_bold',
                         'thumbnail': {'kind': 'scene',
                                       'alt': 'The project heading in bold pale sans type on dark purple '
                                              'with an accent block.',
                                       'background': '#23123A',
                                       'elements': [{'kind': 'rect',
                                                     'x': 244,
                                                     'y': 22,
                                                     'width': 52,
                                                     'height': 16,
                                                     'fill': '#A88DE0'},
                                                    {'kind': 'text',
                                                     'x': 24,
                                                     'y': 57,
                                                     'width': 272,
                                                     'height': 116,
                                                     'text': 'SESSİZ YÖRÜNGE',
                                                     'font': 'sans',
                                                     'font_size': 34,
                                                     'weight': 800,
                                                     'tracking': 'tight',
                                                     'color': '#F5EFFA'}]}}]}],
 'actions': [{'id': 'apply_quiet',
              'label': 'Apply quiet hierarchy',
              'instruction': 'Reduce headline weight and increase spacing on the selected version.',
              'kind': 'revision'},
             {'id': 'apply_bold',
              'label': 'Apply bold hierarchy',
              'instruction': 'Increase headline weight and strengthen the title/body contrast on the '
                             'selected version.',
              'kind': 'revision'}]}

COMPOSITION_DESCRIPTION = (
    "For initial visual branding ideation, no pre-existing artwork or revision request is required to start genuinely new production. Preserve any user-required logos, templates or reference assets. Check the current host's suitable creative tool separately from Idemind storage tools; an app-scoped inventory does not establish host-wide native generation unavailability. Use a supported same-conversation native route when available, without inventing a mode-switch API, and create the requested separate real direction assets and register/ingest each in the confirmed project. Use visual_choices with choices [{id,label,detail,artifact_id}], no actions for these read-only navigation cards, then render_design_workspace. Selection opens that exact real artifact with a revision field; it is not approval or a generation request. A single contact sheet or filenames do not satisfy separate image-backed cards. If actual file transport is unavailable, expose real supported image attachments and state the blocker; never fabricate IDs or bytes. "
    "This composition tool runs after real assets exist; that requirement does not gate initial image generation. For decisions about an existing design, compose only when the current request, selected real design and fresh scoped context leave a meaningful choice unresolved. "
    "Clear revision instructions for an existing selected original go directly to create_revision_request and the actual edit. A clear initial creation request goes to the available creative tool first, without inventing a revision base. No fixed menu or required card count. "
    "Every NEW option card needs exactly one visual: thumbnail scene OR artifact_id for a verified real variant. "
    "Use brief-specific typography, palette, mini layout or combinations; repeating the same base image does not show different directions. "
    "Scenes are fixed 320x200 direction examples, 1-12 flat rect/ellipse/line/text/artifact primitives, bounded coordinates, hex colors and generic font tokens. Always declare background explicitly. "
    "Text against a known solid underlay must have at least 3:1 contrast; this limited check does not verify text over images or overall readability. Inspect real artifact crops, or retain the full-image crop when tight framing cannot be verified. "
    "Use actual project wording and a one-sentence option.detail difference. No arbitrary HTML/CSS/SVG/URLs/fonts, image bytes or executable fields. "
    "For an already user-authorized one-output apply-on-selection flow, use kind=revision, a visible apply action.label (Turkish: 'Bu yönü uygula'), and visible explanation/detail stating that selection requests one new version to be generated and saved. "
    "Preserve the user's explicit prior same-conversation authorization for that scope; labels, kind and hidden action text are not approval. Keep choice-only or explanatory flows as clarification. "
    "Every option, question and slider has its OWN distinct action_id matching exactly one actions entry. Never reuse an action_id, even across nodes. "
    "Explanation/comparison/group/visual_choices nodes have no actions. Minimal options/actions fragment: "
    + json.dumps(COMPOSITION_EXAMPLE, ensure_ascii=False, separators=(",", ":")) + ". "
    "Adapt the example to the actual task; SESSİZ YÖRÜNGE is synthetic example wording, not a default heading. Scenes never claim completed artwork or exact brand fonts. "
    "Fill project_id/base_artifact_id/base_sha256/observed_project_revision from fresh get_design_workspace; add title, rationale and exact context_refs. "
    "Artifact/feedback reference revision is that record's project_revision; source/memory uses its own revision. Scene artifact layers must use verified unexpired project previews and retain their dependencies. "
    "Never guess IDs, revisions or hashes. On context_invalidated/revision conflict refresh scoped state and re-evaluate dependencies; never remove forgotten context just to pass. "
    "On validation_error or invalid schema inspect the schema, distinct visuals and action mapping, correct the payload once, then stop and explain if still rejected. "
    "Use a new key for a changed composition, retain the same key for exact retries. After initial compose, call render_design_workspace for that project/base; composition alone does not display cards. "
    "Omit a replacement render only for a matching active fullscreen continuation of an actually received canonical widget request, as the presentation rule requires. A previously open widget alone is not an exemption. "
    "No image generation or file picker is needed just to compose a scene. Choices continue through ui/message in this same conversation; no hidden model or inferred approval."
)
