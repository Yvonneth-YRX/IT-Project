"""Forms for player-authored catalogue content."""

from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

from .models import GameReview, PlayerProfile


COMMON_GAME_GENRES = (
    "Action",
    "Adventure",
    "Casual",
    "Indie",
    "RPG",
    "Simulation",
    "Strategy",
    "Sports",
    "Racing",
    "Puzzle",
)


class PlayerRegistrationForm(UserCreationForm):
    """Create an ordinary account with the display name required by player pages."""

    email = forms.EmailField(required=True)
    display_name = forms.CharField(max_length=120)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email", "display_name")

    def clean_email(self):
        """Prevent one email address from silently creating multiple accounts."""
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account already uses this email address.")
        return email


class PlayerProfileForm(forms.ModelForm):
    """Allow a player to edit identity fields without changing derived analytics."""

    email = forms.EmailField(required=True)
    remove_avatar = forms.BooleanField(required=False)

    class Meta:
        model = PlayerProfile
        fields = ("display_name", "avatar", "bio")
        widgets = {
            "display_name": forms.TextInput(
                attrs={"placeholder": "How your name appears to other players"}
            ),
            "avatar": forms.FileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}),
            "bio": forms.Textarea(
                attrs={
                    "rows": 4,
                    "maxlength": 240,
                    "placeholder": "Share a short introduction or the kinds of games you enjoy.",
                }
            ),
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["email"].initial = user.email

    def clean_display_name(self):
        """Reject a display name made only from whitespace."""
        display_name = self.cleaned_data["display_name"].strip()
        if len(display_name) < 2:
            raise forms.ValidationError("Use at least two characters for your display name.")
        return display_name

    def clean_email(self):
        """Keep email addresses unique while allowing the current value."""
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exclude(id=self.user.id).exists():
            raise forms.ValidationError("Another account already uses this email address.")
        return email

    def clean_avatar(self):
        """Limit uploaded avatars to a small, browser-safe image file."""
        avatar = self.cleaned_data.get("avatar")
        if avatar and getattr(avatar, "size", 0) > 2 * 1024 * 1024:
            raise forms.ValidationError("Avatar images must be no larger than 2 MB.")
        content_type = getattr(avatar, "content_type", "")
        if content_type and content_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise forms.ValidationError("Upload a PNG, JPEG or WebP image.")
        return avatar

    def clean(self):
        """Require one clear avatar action when a replacement is also selected."""
        cleaned_data = super().clean()
        if self.files.get("avatar") and cleaned_data.get("remove_avatar"):
            raise forms.ValidationError(
                "Choose a new avatar or remove the current one, not both."
            )
        return cleaned_data

    def save(self, commit=True):
        """Save the profile and its account email as one form operation."""
        profile = super().save(commit=False)
        if self.cleaned_data.get("remove_avatar"):
            profile.avatar = ""
        self.user.email = self.cleaned_data["email"]
        if commit:
            profile.save()
            self.user.save(update_fields=["email"])
        return profile


class PlayerOnboardingForm(forms.Form):
    """Collect explicit cold-start preferences without presenting them as behaviour."""

    genres = forms.MultipleChoiceField(
        choices=[(genre, genre) for genre in COMMON_GAME_GENRES],
        widget=forms.CheckboxSelectMultiple,
    )

    def clean_genres(self):
        """Require enough signals to avoid an arbitrary one-genre profile."""
        genres = self.cleaned_data["genres"]
        if len(genres) < 3:
            raise forms.ValidationError("Choose at least three genres.")
        return genres


class GameReviewForm(forms.ModelForm):
    """Validate a concise rating and written review for one game."""

    class Meta:
        model = GameReview
        fields = ["rating", "comment"]
        widgets = {
            "rating": forms.RadioSelect(),
            "comment": forms.Textarea(
                attrs={
                    "rows": 6,
                    "placeholder": "What worked well, and what should other players know?",
                }
            ),
        }

    def clean_comment(self):
        """Reject comments that contain no meaningful text."""
        comment = self.cleaned_data["comment"].strip()
        if len(comment) < 10:
            raise forms.ValidationError("Please write at least 10 characters.")
        return comment
