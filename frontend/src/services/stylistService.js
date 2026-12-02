import axios from "axios";
import { API_BASE_URL } from "../config/api";

export const generateStylingRecommendation = async ({
  occasion = "casual",
  season = "summer",
  style = "smart casual",
  color = "Any",
} = {}) => {
  const userEmail =
    localStorage.getItem("userEmail") || "jagan@gmail.com";

  const response = await axios.post(
    `${API_BASE_URL}/stylist/generate`,
    {
      user_email: userEmail,
      occasion,
      season,
      style,
      color,
    }
  );

  return response.data;
};